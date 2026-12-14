#!/usr/bin/env python3
"""Prove ``POST /api/settings`` (and a following settings GET) behaves alike.

Each scenario seeds two identical temp trees (one per backend), starts the real
Python handler in-process over the Python tree and a fresh ``belphegord`` over
the Rust tree, then sends every case to both sides in order. A successful write
mutates only its side's tree, so responses, resulting ``config.toml`` bytes
(root-masked) and file/parent modes all have to match after every case.
Rejections are also marked ``no_write`` and must leave each side's tree
untouched.

Scenarios cover:
- an existing layout with comments, quoted TOML keys, unknown ``[extra]`` /
  ``[tools]`` / ``[secrets]`` tables and trailing comments: update an existing
  key, insert a missing key in an existing section, append a missing section,
  no-op same-value update, secret/read-only/validation rejections, restart
  true/false/truthy shapes, and a GET after writes;
- a CRLF file: Python's ``Path.read_text()`` uses universal newlines, so a
  no-op/rejected write leaves the CRLF bytes untouched while a changing write
  rewrites LF; both sides are compared byte for byte;
- validation errors (unknown/secret/read-only, single-line, select/bool/int/
  float/url/path/list/json/model rules, bounds, malformed JSON, bad request
  shape) with no write;
- a missing config created from schema defaults plus the legacy env seed
  (known settings incl. secrets, ``[extra]`` unknown keys, retired ``PLANKA_*``
  dropped, malformed known legacy values skipped), then a refreshed GET.

    python3 tools/parity/settings_write_parity.py              # build + compare
    python3 tools/parity/settings_write_parity.py --no-build   # reuse the binary
    python3 tools/parity/settings_write_parity.py --python-only # harness self-check

Exit codes: 0 clean, 1 any diff, 2 setup failure (cargo/binary/server/fixture).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

# ``runtime`` indexes WEBHOOK_SECRET at import; scenarios replace runtime.ENV.
os.environ.setdefault("WEBHOOK_SECRET", "parity-bootstrap")

import check_parity  # noqa: E402
import check_rust  # noqa: E402
import config as config_mod  # noqa: E402
from belphegor import runtime  # noqa: E402
from belphegor.web import server as web_server  # noqa: E402

SETTINGS_PATH = "/api/settings"
DEFAULT_TIMEOUT = 10.0
TMP_MASK = "<tmp>"
BUILD_MASK = "<build>"
_BUILD_RE = re.compile(r"\+build\.[0-9A-Za-z.-]+")
_ENV_KEYS = ("HOME", "BELPHEGOR_CONFIG_FILE", "BELPHEGOR_ENV_FILE")
_OK_KEYS = ["ok", "updated", "restarting", "restart_required", "restart_keys"]


class SetupError(RuntimeError):
    """The harness could not build or start one of the two servers (exit 2)."""


# --- mask / normalize -------------------------------------------------------


def mask_string(value: str, roots: tuple[str, ...]) -> str:
    for root in sorted(roots, key=len, reverse=True):
        value = value.replace(root, TMP_MASK)
    return _BUILD_RE.sub(BUILD_MASK, value)


def normalize(payload, roots: tuple[str, ...]):
    if isinstance(payload, dict):
        return {key: normalize(value, roots) for key, value in payload.items()}
    if isinstance(payload, list):
        return [normalize(item, roots) for item in payload]
    if isinstance(payload, str):
        return mask_string(payload, roots)
    return payload


def diff_bodies(python_raw: str, rust_raw: str, roots: tuple[str, ...]) -> list[str]:
    left = mask_string(python_raw, roots)
    right = mask_string(rust_raw, roots)
    if left == right:
        return []
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)),
    )
    return [
        f"raw body: byte {index}: {left[index:index + 60]!r} != "
        f"{right[index:index + 60]!r}"
    ]


def mask_bytes(raw: bytes, roots: tuple[str, ...]) -> bytes:
    out = raw
    for root in sorted(roots, key=len, reverse=True):
        out = out.replace(root.encode("utf-8"), TMP_MASK.encode("utf-8"))
    return out


def _octal_mode(st_mode: int) -> str:
    return oct(stat.S_IMODE(st_mode))


# --- fixtures / cases -------------------------------------------------------


def _post(
    name: str,
    payload: dict | None = None,
    *,
    raw_body: bytes | None = None,
    expect: int = 200,
    error: str | None = None,
    no_write: bool = False,
    updated: dict | None = None,
    restarting: bool | None = None,
    restart_required: bool | None = None,
    restart_keys: list[str] | None = None,
    body_fields: dict | None = None,
    state_contains=(),
    state_not_contains=(),
) -> dict:
    if raw_body is None:
        raw_body = json.dumps(payload if payload is not None else {}).encode("utf-8")
    return {
        "name": name,
        "method": "POST",
        "body": raw_body,
        "expect": expect,
        "error": error,
        "no_write": no_write,
        "updated": updated,
        "restarting": restarting,
        "restart_required": restart_required,
        "restart_keys": restart_keys,
        "body_fields": body_fields,
        "state_contains": tuple(state_contains),
        "state_not_contains": tuple(state_not_contains),
    }


def _get(name: str, *, body_fields: dict | None = None, expect: int = 200) -> dict:
    return {
        "name": name,
        "method": "GET",
        "body": None,
        "expect": expect,
        "error": None,
        "no_write": False,
        "updated": None,
        "restarting": None,
        "restart_required": None,
        "restart_keys": None,
        "body_fields": body_fields,
        "state_contains": (),
        "state_not_contains": (),
    }


EXISTING_TOML = """\
# bridge config
config_version = 1

[models]
# user comment stays above
"opencode" = "old/model"  # pinned
opencode_agent = "build"

[secrets]
webhook_secret = "keep-me-secret"
opencode_config_content = "{\\"token\\":\\"keep\\"}"

[extra]
CUSTOM_FLAG = "yes"

[tools]
custom_tool = "value"

# trailing footer comment
"""

CRLF_TOML = (
    "# crlf config\r\n"
    "[models]\r\n"
    'opencode_agent = "build"\r\n'
    "\r\n"
    "[secrets]\r\n"
    'webhook_secret = "crlf-secret"\r\n'
)

SIMPLE_TOML = "[runtime]\nmax_concurrent = 2\n"

LEGACY_ENV = """\
export BELPHEGOR_MAX_CONCURRENT=5
BELPHEGOR_RUN_TIMEOUT=1800
BELPHEGOR_REQUIRE_INTAKE=yes
BELPHEGOR_OPENCODE_MODEL="a/model, b/model"
WEBHOOK_SECRET="legacy-secret"
OPENCODE_CONFIG_CONTENT={"api_key":"legacy-key"}
BELPHEGOR_REPOS="one={root}/one, two={root}/two"
PLANKA_TOKEN="retired-secret"
CUSTOM_ENV=kept # trailing comment
BELPHEGOR_MODEL_CATALOG_TIMEOUT=abc
"""


def existing_layout_scenario() -> dict:
    return {
        "name": "existing_layout",
        "toml": EXISTING_TOML,
        "env_file": None,
        "env": {
            "BELPHEGOR_REPOS_ROOT": "{root}/repos",
            "BELPHEGOR_MAX_ATTACHMENT_MB": "64",
        },
        "secrets": ("keep-me-secret", "new-secret-value"),
        "cases": [
            _get("get_initial", body_fields={"BELPHEGOR_OPENCODE_MODEL": "old/model"}),
            _post(
                "secret_rejected_no_write",
                {"settings": {"WEBHOOK_SECRET": "new-secret-value"}},
                expect=400,
                error="Setting 'WEBHOOK_SECRET' is not editable via UI",
                no_write=True,
                state_contains=('webhook_secret = "keep-me-secret"',),
            ),
            _post(
                "readonly_rejected_no_write",
                {"settings": {"BELPHEGOR_PORT": "9999"}},
                expect=400,
                error="Setting 'BELPHEGOR_PORT' is not editable via UI",
                no_write=True,
            ),
            _post(
                "update_existing_key_with_trailing_comment",
                {"settings": {"BELPHEGOR_OPENCODE_MODEL": "new/model"}},
                updated={"BELPHEGOR_OPENCODE_MODEL": "new/model"},
                restarting=False,
                restart_required=True,
                restart_keys=["BELPHEGOR_OPENCODE_MODEL"],
                state_contains=(
                    'opencode = ["new/model"]  # pinned',
                    'webhook_secret = "keep-me-secret"',
                    'CUSTOM_FLAG = "yes"',
                    "[tools]",
                    "# trailing footer comment",
                ),
            ),
            _post(
                "insert_missing_key_in_existing_section",
                {"settings": {"BELPHEGOR_REVIEWER_MODEL": "rev/model"}},
                updated={"BELPHEGOR_REVIEWER_MODEL": "rev/model"},
                restart_required=True,
                restart_keys=["BELPHEGOR_REVIEWER_MODEL"],
                state_contains=(
                    'opencode_agent = "build"\nreviewer = "rev/model"\n\n[secrets]',
                ),
            ),
            _post(
                "append_missing_section",
                {"settings": {"BELPHEGOR_RUN_TIMEOUT": "120"}},
                updated={"BELPHEGOR_RUN_TIMEOUT": "120"},
                restarting=False,
                restart_required=True,
                restart_keys=["BELPHEGOR_RUN_TIMEOUT"],
                state_contains=("\n[runtime]\nrun_timeout = 120\n",),
            ),
            _post(
                "noop_same_value_no_write",
                {"settings": {"BELPHEGOR_OPENCODE_AGENT": "build"}},
                updated={"BELPHEGOR_OPENCODE_AGENT": "build"},
                restarting=False,
                restart_required=False,
                restart_keys=[],
                no_write=True,
            ),
            _post(
                "restart_true_restart_keys_sorted",
                {
                    "settings": {
                        "BELPHEGOR_RUN_TIMEOUT": "240",
                        "BELPHEGOR_MAX_CONCURRENT": "8",
                    },
                    "restart": True,
                },
                updated={
                    "BELPHEGOR_RUN_TIMEOUT": "240",
                    "BELPHEGOR_MAX_CONCURRENT": "8",
                },
                restarting=True,
                restart_required=True,
                restart_keys=[
                    "BELPHEGOR_MAX_CONCURRENT",
                    "BELPHEGOR_RUN_TIMEOUT",
                ],
            ),
            _post(
                "restart_false_restart_key",
                {
                    "settings": {"BELPHEGOR_RUN_TIMEOUT": "300"},
                    "restart": False,
                },
                updated={"BELPHEGOR_RUN_TIMEOUT": "300"},
                restarting=False,
                restart_required=True,
                restart_keys=["BELPHEGOR_RUN_TIMEOUT"],
            ),
            _post(
                "restart_false_nonrestart_key",
                {
                    "settings": {"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "12.5"},
                    "restart": False,
                },
                updated={"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "12.5"},
                restarting=False,
                restart_required=False,
                restart_keys=[],
                state_contains=("[pricing]\n", "catalog_timeout = 12.5\n"),
            ),
            _post(
                "restart_true_nonrestart_key",
                {
                    "settings": {"BELPHEGOR_PRICING_CACHE_TTL": "120"},
                    "restart": True,
                },
                updated={"BELPHEGOR_PRICING_CACHE_TTL": "120"},
                restarting=True,
                restart_required=False,
                restart_keys=[],
            ),
            _post(
                "restart_truthy_nonbool",
                {
                    "settings": {"BELPHEGOR_PRICING_CACHE_TTL": "600"},
                    "restart": "yes",
                },
                updated={"BELPHEGOR_PRICING_CACHE_TTL": "600"},
                restarting=True,
                restart_required=False,
                restart_keys=[],
            ),
            _post(
                "normalization_and_order",
                {
                    "settings": {
                        "BELPHEGOR_AGENT_PROVIDER": " CLAUDE ",
                        "BELPHEGOR_REQUIRE_INTAKE": "yes",
                        "BELPHEGOR_NOTIFY": " OFF ",
                        "BELPHEGOR_MODEL_CATALOG_TIMEOUT": "3.50",
                        "BELPHEGOR_PRICING_URL": " DISABLED ",
                        "BELPHEGOR_REPOS": " a=/one , b=/two ",
                        "BELPHEGOR_MODEL_PRICING": ' {"m":[1,2]} ',
                        "BELPHEGOR_TASKS_ROOT": "",
                    }
                },
                updated={
                    "BELPHEGOR_AGENT_PROVIDER": "claude",
                    "BELPHEGOR_REQUIRE_INTAKE": "1",
                    "BELPHEGOR_NOTIFY": "off",
                    "BELPHEGOR_MODEL_CATALOG_TIMEOUT": "3.5",
                    "BELPHEGOR_PRICING_URL": "off",
                    "BELPHEGOR_REPOS": "a=/one,b=/two",
                    "BELPHEGOR_MODEL_PRICING": '{"m":[1,2]}',
                    "BELPHEGOR_TASKS_ROOT": "~/workspace/kanban-tasks",
                },
                restarting=False,
                restart_required=True,
                restart_keys=[
                    "BELPHEGOR_AGENT_PROVIDER",
                    "BELPHEGOR_NOTIFY",
                    "BELPHEGOR_REPOS",
                    "BELPHEGOR_REQUIRE_INTAKE",
                    "BELPHEGOR_TASKS_ROOT",
                ],
                state_contains=(
                    'agent_provider = "claude"\n',
                    "require_intake = true\n",
                    'extra_repos = ["a=/one", "b=/two"]\n',
                    'model_pricing = "{\\"m\\":[1,2]}"\n',
                    'tasks_root = "~/workspace/kanban-tasks"\n',
                ),
            ),
            _post(
                "empty_bool_normalizes_to_false",
                {"settings": {"BELPHEGOR_REQUIRE_INTAKE": ""}},
                updated={"BELPHEGOR_REQUIRE_INTAKE": "0"},
                restarting=False,
                restart_required=True,
                restart_keys=["BELPHEGOR_REQUIRE_INTAKE"],
                state_contains=("require_intake = false\n",),
                state_not_contains=("require_intake = true",),
            ),
            _get(
                "get_after_updates",
                body_fields={
                    "BELPHEGOR_OPENCODE_MODEL": "new/model",
                    "BELPHEGOR_REVIEWER_MODEL": "rev/model",
                    "BELPHEGOR_AGENT_PROVIDER": "claude",
                    "BELPHEGOR_NOTIFY": "off",
                    "BELPHEGOR_REPOS": "a=/one,b=/two",
                    "BELPHEGOR_TASKS_ROOT": "~/workspace/kanban-tasks",
                    "BELPHEGOR_MODEL_CATALOG_TIMEOUT": "3.5",
                    "BELPHEGOR_REQUIRE_INTAKE": "0",
                },
            ),
        ],
    }


def crlf_scenario() -> dict:
    return {
        "name": "crlf",
        "toml": CRLF_TOML,
        "env_file": None,
        "env": {},
        "secrets": ("crlf-secret",),
        "cases": [
            _post(
                "reject_secret_no_write_crlf",
                {"settings": {"WEBHOOK_SECRET": "x"}},
                expect=400,
                error="Setting 'WEBHOOK_SECRET' is not editable via UI",
                no_write=True,
                state_contains=("\r\n", 'webhook_secret = "crlf-secret"\r\n'),
            ),
            _post(
                "noop_same_value_no_write_crlf",
                {"settings": {"BELPHEGOR_OPENCODE_AGENT": "build"}},
                updated={"BELPHEGOR_OPENCODE_AGENT": "build"},
                restarting=False,
                restart_required=False,
                restart_keys=[],
                no_write=True,
                state_contains=("\r\n",),
            ),
            _post(
                "changed_update_matches_python_newline_handling",
                {"settings": {"BELPHEGOR_OPENCODE_MODEL": "m1"}},
                updated={"BELPHEGOR_OPENCODE_MODEL": "m1"},
                restart_required=True,
                restart_keys=["BELPHEGOR_OPENCODE_MODEL"],
                state_contains=('opencode = ["m1"]\n',),
            ),
        ],
    }


def validation_scenario() -> dict:
    return {
        "name": "validation",
        "toml": SIMPLE_TOML,
        "env_file": None,
        "env": {},
        "secrets": (),
        "cases": [
            _post(
                "malformed_json",
                raw_body=b"{not json",
                expect=400,
                error=(
                    "Expecting property name enclosed in double quotes: "
                    "line 1 column 2 (char 1)"
                ),
                no_write=True,
            ),
            _post(
                "body_not_object",
                raw_body=b"[]",
                expect=400,
                error="Expected JSON object with 'settings'",
                no_write=True,
            ),
            _post(
                "missing_settings",
                {},
                expect=400,
                error="Expected JSON object with 'settings'",
                no_write=True,
            ),
            _post(
                "settings_not_object",
                {"settings": []},
                expect=400,
                error="Expected JSON object with 'settings'",
                no_write=True,
            ),
            _post(
                "settings_null",
                {"settings": None},
                expect=400,
                error="Expected JSON object with 'settings'",
                no_write=True,
            ),
            _post(
                "unknown_setting",
                {"settings": {"NOPE": "x"}},
                expect=400,
                error="Setting 'NOPE' is not editable via UI",
                no_write=True,
            ),
            _post(
                "secret_webhook",
                {"settings": {"WEBHOOK_SECRET": "x"}},
                expect=400,
                error="Setting 'WEBHOOK_SECRET' is not editable via UI",
                no_write=True,
            ),
            _post(
                "secret_opencode_config",
                {"settings": {"OPENCODE_CONFIG_CONTENT": "{}"}},
                expect=400,
                error="Setting 'OPENCODE_CONFIG_CONTENT' is not editable via UI",
                no_write=True,
            ),
            _post(
                "readonly_setting",
                {"settings": {"BELPHEGOR_PORT": "8788"}},
                expect=400,
                error="Setting 'BELPHEGOR_PORT' is not editable via UI",
                no_write=True,
            ),
            _post(
                "multiline_value",
                {"settings": {"BELPHEGOR_NOTIFY": "auto\nx"}},
                expect=400,
                error="Setting 'BELPHEGOR_NOTIFY' must be single-line",
                no_write=True,
            ),
            _post(
                "select_invalid",
                {"settings": {"BELPHEGOR_NOTIFY": "loud"}},
                expect=400,
                error="BELPHEGOR_NOTIFY must be one of ['auto', 'off']",
                no_write=True,
            ),
            _post(
                "bool_invalid",
                {"settings": {"BELPHEGOR_REQUIRE_INTAKE": "maybe"}},
                expect=400,
                error=(
                    "BELPHEGOR_REQUIRE_INTAKE must be a boolean "
                    "(1/0, true/false, yes/no, on/off)"
                ),
                no_write=True,
            ),
            _post(
                "int_invalid",
                {"settings": {"BELPHEGOR_MAX_CONCURRENT": "x"}},
                expect=400,
                error="BELPHEGOR_MAX_CONCURRENT must be an integer",
                no_write=True,
            ),
            _post(
                "int_too_large",
                {"settings": {"BELPHEGOR_MAX_CONCURRENT": "17"}},
                expect=400,
                error="BELPHEGOR_MAX_CONCURRENT must be at most 16",
                no_write=True,
            ),
            _post(
                "int_too_small",
                {"settings": {"BELPHEGOR_MAX_CONCURRENT": "0"}},
                expect=400,
                error="BELPHEGOR_MAX_CONCURRENT must be at least 1",
                no_write=True,
            ),
            _post(
                "float_invalid",
                {"settings": {"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "x"}},
                expect=400,
                error="BELPHEGOR_MODEL_CATALOG_TIMEOUT must be a number",
                no_write=True,
            ),
            _post(
                "float_nonfinite",
                {"settings": {"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "inf"}},
                expect=400,
                error="BELPHEGOR_MODEL_CATALOG_TIMEOUT must be a finite number",
                no_write=True,
            ),
            _post(
                "float_too_large",
                {"settings": {"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "61"}},
                expect=400,
                error="BELPHEGOR_MODEL_CATALOG_TIMEOUT must be at most 60",
                no_write=True,
            ),
            _post(
                "float_too_small",
                {"settings": {"BELPHEGOR_MODEL_CATALOG_TIMEOUT": "0.5"}},
                expect=400,
                error="BELPHEGOR_MODEL_CATALOG_TIMEOUT must be at least 1",
                no_write=True,
            ),
            _post(
                "pricing_ttl_g_format_bound",
                {"settings": {"BELPHEGOR_PRICING_CACHE_TTL": "2592001"}},
                expect=400,
                error="BELPHEGOR_PRICING_CACHE_TTL must be at most 2.592e+06",
                no_write=True,
            ),
            _post(
                "url_invalid",
                {"settings": {"BELPHEGOR_PRICING_URL": "ftp://example.com"}},
                expect=400,
                error="BELPHEGOR_PRICING_URL must be an http:// or https:// URL",
                no_write=True,
            ),
            _post(
                "path_null_byte",
                {"settings": {"BELPHEGOR_STATE_ROOT": "/tmp/a\u0000b"}},
                expect=400,
                error="BELPHEGOR_STATE_ROOT must not contain null bytes",
                no_write=True,
            ),
            _post(
                "repos_missing_equals",
                {"settings": {"BELPHEGOR_REPOS": "nameonly"}},
                expect=400,
                error="BELPHEGOR_REPOS entries must be name=path",
                no_write=True,
            ),
            _post(
                "repos_empty_side",
                {"settings": {"BELPHEGOR_REPOS": "=path"}},
                expect=400,
                error="BELPHEGOR_REPOS entries must be name=path",
                no_write=True,
            ),
            _post(
                "json_invalid",
                {"settings": {"BELPHEGOR_MODEL_PRICING": "{bad"}},
                expect=400,
                error="BELPHEGOR_MODEL_PRICING must be valid JSON",
                no_write=True,
            ),
            _post(
                "json_not_object",
                {"settings": {"BELPHEGOR_MODEL_PRICING": "[]"}},
                expect=400,
                error="BELPHEGOR_MODEL_PRICING must be a JSON object",
                no_write=True,
            ),
            _post(
                "json_bad_rates_len",
                {"settings": {"BELPHEGOR_MODEL_PRICING": '{"m":[1]}'}},
                expect=400,
                error="BELPHEGOR_MODEL_PRICING values must be lists of 2-4 numbers",
                no_write=True,
            ),
            _post(
                "json_bad_rates_type",
                {"settings": {"BELPHEGOR_MODEL_PRICING": '{"m":[1,true]}'}},
                expect=400,
                error="BELPHEGOR_MODEL_PRICING values must be lists of 2-4 numbers",
                no_write=True,
            ),
            _post(
                "json_bad_rates_string",
                {"settings": {"BELPHEGOR_MODEL_PRICING": '{"m":[1,"2"]}'}},
                expect=400,
                error="BELPHEGOR_MODEL_PRICING values must be lists of 2-4 numbers",
                no_write=True,
            ),
            _post(
                "model_accepts_single_only",
                {"settings": {"BELPHEGOR_REVIEWER_MODEL": "a,b"}},
                expect=400,
                error="BELPHEGOR_REVIEWER_MODEL accepts a single model id, not a list",
                no_write=True,
            ),
            _post(
                "model_required_default",
                {"settings": {"BELPHEGOR_WORKER_MODEL": ""}},
                expect=400,
                error="BELPHEGOR_WORKER_MODEL must be a single non-empty model id",
                no_write=True,
            ),
            _post(
                "valid_select_url_optional_model",
                {
                    "settings": {
                        "BELPHEGOR_AGENT_PROVIDER": "CLAUDE",
                        "BELPHEGOR_PRICING_URL": " OFF ",
                        "BELPHEGOR_REVIEWER_MODEL": "",
                    }
                },
                updated={
                    "BELPHEGOR_AGENT_PROVIDER": "claude",
                    "BELPHEGOR_PRICING_URL": "off",
                    "BELPHEGOR_REVIEWER_MODEL": "",
                },
                restarting=False,
                restart_required=True,
                restart_keys=["BELPHEGOR_AGENT_PROVIDER"],
                state_contains=(
                    'agent_provider = "claude"\n',
                    'url = "off"\n',
                    'reviewer = ""\n',
                ),
            ),
        ],
    }


def missing_config_scenario() -> dict:
    return {
        "name": "missing_config",
        "toml": None,
        "env_file": LEGACY_ENV,
        "env": {},
        "secrets": ("legacy-secret", "legacy-key", "new-secret-value"),
        "cases": [
            _post(
                "reject_secret_before_create",
                {"settings": {"WEBHOOK_SECRET": "new-secret-value"}},
                expect=400,
                error="Setting 'WEBHOOK_SECRET' is not editable via UI",
                no_write=True,
            ),
            _post(
                "reject_validation_before_create",
                {"settings": {"BELPHEGOR_MAX_CONCURRENT": "bad"}},
                expect=400,
                error="BELPHEGOR_MAX_CONCURRENT must be an integer",
                no_write=True,
            ),
            _post(
                "create_from_defaults_and_legacy_seed",
                {
                    "settings": {
                        "BELPHEGOR_MAX_CONCURRENT": "7",
                        "BELPHEGOR_NOTIFY": "off",
                    },
                    "restart": False,
                },
                updated={
                    "BELPHEGOR_MAX_CONCURRENT": "7",
                    "BELPHEGOR_NOTIFY": "off",
                },
                restarting=False,
                restart_required=True,
                restart_keys=[
                    "BELPHEGOR_MAX_CONCURRENT",
                    "BELPHEGOR_NOTIFY",
                ],
                state_contains=(
                    "config_version = 1\n",
                    "max_concurrent = 7\n",
                    'notify = "off"\n',
                    "run_timeout = 1800\n",
                    "require_intake = true\n",
                    'opencode = ["a/model", "b/model"]\n',
                    'webhook_secret = "legacy-secret"\n',
                    'opencode_config_content = "{\\"api_key\\":\\"legacy-key\\"}"\n',
                    'extra_repos = ["one={root}/one", "two={root}/two"]\n',
                    '[extra]\nCUSTOM_ENV = "kept"\n',
                    "catalog_timeout = 10.0\n",
                ),
                state_not_contains=("PLANKA_TOKEN", "retired-secret"),
            ),
            _post(
                "seeded_same_value_no_restart_no_write",
                {"settings": {"BELPHEGOR_RUN_TIMEOUT": "1800"}},
                updated={"BELPHEGOR_RUN_TIMEOUT": "1800"},
                restarting=False,
                restart_required=False,
                restart_keys=[],
                no_write=True,
            ),
            _get(
                "get_after_create_refresh",
                body_fields={
                    "BELPHEGOR_MAX_CONCURRENT": "7",
                    "BELPHEGOR_NOTIFY": "off",
                    "BELPHEGOR_RUN_TIMEOUT": "1800",
                    "BELPHEGOR_REQUIRE_INTAKE": "1",
                    "BELPHEGOR_OPENCODE_MODEL": "a/model,b/model",
                },
            ),
        ],
    }


def scenarios() -> list[dict]:
    return [
        existing_layout_scenario(),
        crlf_scenario(),
        validation_scenario(),
        missing_config_scenario(),
    ]


# --- servers -----------------------------------------------------------------


class PythonServer:
    """The real Python handler in-process over one side's config/env tree."""

    def __init__(self, config_path: Path, env_map: dict[str, str]):
        self.config_path = config_path
        self.env_map = env_map
        self.server: web_server.DisconnectQuietHTTPServer | None = None
        self.saved: dict[str, object] = {}
        self.saved_env: dict[str, str | None] = {}
        self.saved_shutdown_state: dict[str, object] = {}
        self.saved_shutdown = False
        self.base_url = ""

    def __enter__(self) -> "PythonServer":
        self.saved = {
            name: getattr(runtime, name)
            for name in ("CONFIG_FILE_PATH", "ENV", "ENV_FILE_PATH")
        }
        self.saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        self.saved_shutdown_state = dict(runtime.SHUTDOWN_STATE)
        self.saved_shutdown = runtime.SHUTDOWN.is_set()
        runtime.CONFIG_FILE_PATH = self.config_path
        runtime.ENV = config_mod.load_config_env(self.env_map, path=self.config_path)
        runtime.ENV_FILE_PATH = Path(self.env_map["BELPHEGOR_ENV_FILE"])
        for key in _ENV_KEYS:
            if key in self.env_map:
                os.environ[key] = self.env_map[key]
        self.server = web_server.DisconnectQuietHTTPServer(
            ("127.0.0.1", 0), web_server.Handler
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *_exc) -> bool:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        for name, value in self.saved.items():
            setattr(runtime, name, value)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        runtime.SHUTDOWN_STATE.clear()
        runtime.SHUTDOWN_STATE.update(self.saved_shutdown_state)
        if self.saved_shutdown:
            runtime.SHUTDOWN.set()
        else:
            runtime.SHUTDOWN.clear()
        return False


class RustServer:
    """A fresh ``belphegord`` on a free port over the other side's tree."""

    def __init__(self, env_map: dict[str, str], verbose: bool = False):
        self.env_map = env_map
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []
        self.base_url = ""

    def __enter__(self) -> "RustServer":
        if not check_rust.BINARY.is_file():
            raise SetupError(f"binary missing: {check_rust.BINARY}")
        port = check_rust.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(
            [str(check_rust.BINARY), "--bind", "127.0.0.1", "--port", str(port)],
            env=self.env_map,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        if not check_rust.wait_ready(self.base_url, self.proc):
            check_rust.quit_server(self.proc)
            raise SetupError(
                f"belphegord not ready at {self.base_url} within "
                f"{check_rust.READY_TIMEOUT:.0f}s (exit {self.proc.poll()}): "
                + " | ".join(self.tail)
            )
        return self

    def _pump(self) -> None:
        for line in self.proc.stdout or ():
            self.tail.append(line.rstrip())
            if self.verbose:
                print(line, end="", file=sys.stderr)

    def __exit__(self, *_exc) -> bool:
        if self.proc is not None:
            check_rust.quit_server(self.proc)
        return False


# --- requests ----------------------------------------------------------------


def request(base_url: str, case: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    method = case["method"]
    url = base_url.rstrip("/") + SETTINGS_PATH
    data = case["body"] if method == "POST" else None
    headers = {"Accept": "application/json"}
    if method == "POST":
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, raw_bytes = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw_bytes = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "body": None, "raw": None, "error": str(exc)}
    raw = raw_bytes.decode("utf-8", "replace")
    try:
        return {
            "status": status,
            "body": json.loads(raw),
            "raw": raw,
            "error": None,
        }
    except ValueError as exc:
        return {
            "status": status,
            "body": None,
            "raw": raw,
            "error": f"body is not JSON: {exc}: {raw[:200]!r}",
        }


# --- state -------------------------------------------------------------------


def seed_side(tree: Path, scenario: dict) -> tuple[Path, dict[str, str]]:
    (tree / "home").mkdir(parents=True, exist_ok=True)
    root_text = str(tree)
    if scenario["toml"] is not None:
        config_path = tree / "config.toml"
        config_path.write_bytes(
            scenario["toml"].replace("{root}", root_text).encode("utf-8")
        )
    else:
        config_path = tree / "config.toml"
    env_path = tree / "env"
    if scenario["env_file"] is not None:
        env_path.write_bytes(
            scenario["env_file"].replace("{root}", root_text).encode("utf-8")
        )
    env_map = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tree / "home"),
        "BELPHEGOR_CONFIG_FILE": str(config_path),
        "BELPHEGOR_ENV_FILE": str(env_path),
        "BELPHEGOR_BOARD_DB": str(tree / "board.sqlite3"),
        "BELPHEGOR_STATE_ROOT": str(tree / "state"),
    }
    for key, value in scenario["env"].items():
        env_map[key] = value.replace("{root}", root_text)
    return config_path, env_map


def config_state(config_path: Path, root: str) -> dict:
    exists = config_path.is_file()
    parent = config_path.parent
    state = {
        "exists": exists,
        "bytes": None,
        "mode": None,
        "dir_mode": (
            _octal_mode(parent.stat().st_mode) if parent.exists() else None
        ),
    }
    if exists:
        state["bytes"] = mask_bytes(config_path.read_bytes(), (root,))
        state["mode"] = _octal_mode(config_path.stat().st_mode)
    return state


def diff_state(python_state: dict, rust_state: dict) -> list[str]:
    diffs: list[str] = []
    for key in ("exists", "mode", "dir_mode"):
        if python_state[key] != rust_state[key]:
            diffs.append(
                f"config {key}: {python_state[key]!r} != {rust_state[key]!r}"
            )
    left = python_state["bytes"]
    right = rust_state["bytes"]
    if left != right:
        if left is None or right is None:
            diffs.append(f"config bytes: {left!r} != {right!r}")
        else:
            index = next(
                (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
                min(len(left), len(right)),
            )
            diffs.append(
                f"config bytes at byte {index}: "
                f"{left[index:index + 60]!r} != {right[index:index + 60]!r}"
            )
    return diffs


# --- assertions --------------------------------------------------------------


def shape_diffs(case: dict, status: int, body) -> list[str]:
    if not isinstance(body, dict):
        return [f"$.body: expected an object, got {type(body).__name__}"]
    if status == 200 and case["method"] == "GET":
        if len(body) != 30:
            return [f"$.body: {len(body)} editable keys != 30"]
        return []
    if status == 200:
        if list(body.keys()) != _OK_KEYS:
            return [f"$.body keys: {list(body.keys())!r} != {_OK_KEYS!r}"]
        diffs = []
        if body.get("ok") is not True:
            diffs.append("$.ok: expected true")
        if not isinstance(body.get("updated"), dict):
            diffs.append("$.updated: expected an object")
        if not isinstance(body.get("restarting"), bool):
            diffs.append("$.restarting: expected a boolean")
        if not isinstance(body.get("restart_required"), bool):
            diffs.append("$.restart_required: expected a boolean")
        if not isinstance(body.get("restart_keys"), list):
            diffs.append("$.restart_keys: expected a list")
        return diffs
    if status == 400:
        if list(body.keys()) != ["error"] or not isinstance(body.get("error"), str):
            return [f"$.body: expected {{'error': str}}, got {body!r}"]
    return []


def diff_reference(case: dict, python: dict) -> list[str]:
    if python["error"]:
        return [f"python: {python['error']}"]
    diffs: list[str] = []
    if python["status"] != case["expect"]:
        diffs.append(
            f"python status: {case['expect']!r} != {python['status']!r}"
        )
    diffs.extend(shape_diffs(case, python["status"], python["body"]))
    body = python["body"] or {}
    if case.get("error") is not None and body.get("error") != case["error"]:
        diffs.append(
            f"python error: {body.get('error')!r} != {case['error']!r}"
        )
    if case.get("updated") is not None:
        expected_items = list(case["updated"].items())
        actual = body.get("updated")
        actual_items = list(actual.items()) if isinstance(actual, dict) else actual
        if actual_items != expected_items:
            diffs.append(
                f"python updated: {actual_items!r} != {expected_items!r}"
            )
    for field in ("restarting", "restart_required", "restart_keys"):
        expected = case.get(field)
        if expected is not None and body.get(field) != expected:
            diffs.append(
                f"python {field}: {body.get(field)!r} != {expected!r}"
            )
    for key, value in (case.get("body_fields") or {}).items():
        if body.get(key) != value:
            diffs.append(
                f"python body[{key!r}]: {body.get(key)!r} != {value!r}"
            )
    return diffs


def diff_answers(python: dict, rust: dict, roots: tuple[str, ...]) -> list[str]:
    diffs: list[str] = []
    for side, result in (("python", python), ("rust", rust)):
        if result["error"]:
            diffs.append(f"{side}: {result['error']}")
    if diffs:
        return diffs
    if python["status"] != rust["status"]:
        diffs.append(f"$.status: {python['status']!r} != {rust['status']!r}")
    left = normalize(python["body"], roots)
    right = normalize(rust["body"], roots)
    diffs.extend(check_parity.compare(left, right))
    diffs.extend(
        check_parity.compare_key_order(
            check_parity.key_order(left), check_parity.key_order(right)
        )
    )
    diffs.extend(diff_bodies(python["raw"], rust["raw"], roots))
    return diffs


def check_state(
    case: dict,
    side: str,
    state: dict,
    before: dict | None = None,
) -> list[str]:
    diffs: list[str] = []
    data = state.get("bytes")
    for needle in case.get("state_contains", ()):
        encoded = needle.replace("{root}", TMP_MASK).encode("utf-8")
        if data is None or encoded not in data:
            diffs.append(f"{side} config missing {needle!r}")
    for needle in case.get("state_not_contains", ()):
        encoded = needle.replace("{root}", TMP_MASK).encode("utf-8")
        if data is not None and encoded in data:
            diffs.append(f"{side} config unexpectedly contains {needle!r}")
    if case.get("no_write") and before is not None and before != state:
        diffs.append(f"{side} config changed on a no-write case")
    return diffs


def check_secrets(
    answers: list[tuple[str, str]], secrets: tuple[str, ...]
) -> list[str]:
    return [
        f"{name}: leaked a secret value"
        for name, raw in answers
        for secret in secrets
        if secret in raw
    ]


def _emit(name: str, diffs: list[str]) -> bool:
    if not diffs:
        print(f"OK {name}")
        return False
    print(f"DIFF {name}")
    for line in diffs:
        print(f"  {line}")
    return True


def reset_python_shutdown() -> None:
    runtime.SHUTDOWN.clear()
    runtime.SHUTDOWN_STATE["reason"] = "stop"
    runtime.SHUTDOWN_STATE["last_signal"] = 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare POST /api/settings (and settings GET) on Python and belphegord."
    )
    parser.add_argument(
        "--no-build", action="store_true", help="reuse rust/target/debug/belphegord"
    )
    parser.add_argument(
        "--python-only",
        action="store_true",
        help="skip belphegord: pin the Python side and print masked bodies",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="stream the server's output"
    )
    args = parser.parse_args(argv)

    if not args.python_only:
        if not args.no_build:
            if shutil.which("cargo") is None:
                print(
                    "settings_write_parity: cargo not found on PATH; install Rust or "
                    "pass --no-build with an existing binary",
                    file=sys.stderr,
                )
                return 2
            code = check_rust.build(ROOT / "rust" / "Cargo.toml")
            if code != 0:
                print(
                    f"settings_write_parity: cargo build failed (exit {code})",
                    file=sys.stderr,
                )
                return 2
        if not check_rust.BINARY.is_file():
            print(
                f"settings_write_parity: binary missing: {check_rust.BINARY}",
                file=sys.stderr,
            )
            return 2

    ok = total = 0
    leaked = False
    with tempfile.TemporaryDirectory(prefix="belphegor-settings-write-parity-") as tmp_name:
        base = Path(tmp_name).resolve()
        for scenario in scenarios():
            tree_base = base / scenario["name"]
            py_tree = tree_base / "python"
            rust_tree = tree_base / "rust"
            py_config, py_env = seed_side(py_tree, scenario)
            rust_config, rust_env = seed_side(rust_tree, scenario)
            py_root = str(py_tree)
            rust_root = str(rust_tree)
            roots = (py_root, rust_root)
            answers: list[tuple[str, str]] = []
            try:
                with PythonServer(py_config, py_env) as python:
                    if args.python_only:
                        for case in scenario["cases"]:
                            name = f"{scenario['name']}/{case['name']}"
                            before = config_state(py_config, py_root)
                            python_result = request(python.base_url, case)
                            reset_python_shutdown()
                            after = config_state(py_config, py_root)
                            diffs = diff_reference(case, python_result)
                            diffs.extend(
                                check_state(case, "python", after, before=before)
                            )
                            if python_result["raw"] is not None:
                                answers.append((name, python_result["raw"]))
                            if not _emit(name, diffs):
                                ok += 1
                            masked = (
                                mask_string(python_result["raw"], roots)
                                if python_result["raw"] is not None
                                else ""
                            )
                            if masked:
                                print(f"  {masked}")
                            total += 1
                    else:
                        with RustServer(rust_env, verbose=args.verbose) as rust:
                            for case in scenario["cases"]:
                                name = f"{scenario['name']}/{case['name']}"
                                py_before = config_state(py_config, py_root)
                                rust_before = config_state(rust_config, rust_root)
                                python_result = request(python.base_url, case)
                                reset_python_shutdown()
                                rust_result = request(rust.base_url, case)
                                py_after = config_state(py_config, py_root)
                                rust_after = config_state(rust_config, rust_root)
                                diffs = diff_reference(case, python_result)
                                if not diffs:
                                    diffs.extend(
                                        diff_answers(python_result, rust_result, roots)
                                    )
                                diffs.extend(diff_state(py_after, rust_after))
                                diffs.extend(
                                    check_state(
                                        case, "python", py_after, before=py_before
                                    )
                                )
                                diffs.extend(
                                    check_state(
                                        case, "rust", rust_after, before=rust_before
                                    )
                                )
                                for side, result in (
                                    ("python", python_result),
                                    ("rust", rust_result),
                                ):
                                    if result["raw"] is not None:
                                        answers.append((name, result["raw"]))
                                failed = _emit(name, diffs)
                                total += 1
                                if not failed:
                                    ok += 1
            except SetupError as exc:
                print(f"settings_write_parity: {exc}", file=sys.stderr)
                return 2
            leaks = check_secrets(answers, scenario.get("secrets", ()))
            if leaks:
                _emit(f"{scenario['name']}/secret leak", leaks)
                leaked = True
    suffix = " (python-only)" if args.python_only else ""
    print(f"settings write parity: {ok}/{total} requests OK{suffix}")
    return 1 if ok != total or leaked else 0


if __name__ == "__main__":
    raise SystemExit(main())
