#!/usr/bin/env python3
"""Prove ``belphegor/pr_links.py`` parsing/merge/sidecar fixtures match Rust.

Builds the Python oracle fixture for URL parse/normalize/find/pr_repo,
canonical comments, merge/dedupe, secret redaction, remote URL parsing,
``should_sync`` and sidecar load/save (formatting, modes, legacy list, corrupt
JSON), stores it at ``rust/tests/fixtures/pr_links_parity.json`` on
``--capture``, re-checks the live Python oracle against that fixture, then runs
``cargo test --test pr_links fixture_matches_python`` so the Rust module must
match the same bytes/states.

    python3 tools/parity/pr_links_parity.py              # verify + run Rust
    python3 tools/parity/pr_links_parity.py --capture    # recapture fixture
    python3 tools/parity/pr_links_parity.py --python-only

Exit codes: 0 clean, 1 diff, 2 setup/build failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("WEBHOOK_SECRET", "pr-links-parity")

from belphegor import pr_links, runtime  # noqa: E402

FIXTURE = ROOT / "rust" / "tests" / "fixtures" / "pr_links_parity.json"
UPDATED_RE = re.compile(r'("updated_at": ")[^"]*(")')


def normalize_updated_at(raw: str) -> str:
    return UPDATED_RE.sub(r"\1<ts>\2", raw)


def make_link(url: str, **extra) -> dict:
    link = {
        "url": url,
        "repo": "o/r",
        "branch": "fix/x",
        "state": "open",
        "source": "gh",
        "first_seen_at": "2026-01-01T00:00:00+00:00",
        "announced": False,
    }
    link.update(extra)
    return link


def sidecar_case(
    name: str,
    *,
    task_id: str,
    op: str,
    initial: str | None = None,
    links: list | None = None,
    last_checked_at: str | None = None,
    last_error: str | None = None,
) -> dict:
    saved_root = runtime.REPORTS_DIR
    with tempfile.TemporaryDirectory(prefix="belphegor-prlinks-parity-") as tmp:
        reports = Path(tmp) / "reports"
        runtime.REPORTS_DIR = reports
        try:
            path = reports / f"{task_id}.prs.json"
            if initial is not None:
                reports.mkdir(parents=True, exist_ok=True)
                path.write_text(initial, encoding="utf-8")
            written = None
            if op == "save_pr_links":
                written = pr_links.save_pr_links(task_id, links or [])
            elif op == "save_state":
                written = pr_links.save_pr_link_state(
                    task_id,
                    links or [],
                    last_checked_at=last_checked_at,
                    last_error=last_error,
                )
            state = pr_links.load_pr_link_state(task_id)
            expect_bytes = None
            expect_mode = None
            if written is not None:
                expect_bytes = normalize_updated_at(
                    written.read_text(encoding="utf-8")
                )
                expect_mode = format(stat.S_IMODE(written.stat().st_mode), "04o")
            return {
                "name": name,
                "task_id": task_id,
                "op": op,
                "initial": initial,
                "links": links,
                "last_checked_at": last_checked_at,
                "last_error": last_error,
                "expect_state": state,
                "expect_bytes": expect_bytes,
                "expect_mode": expect_mode,
            }
        finally:
            runtime.REPORTS_DIR = saved_root


def build_fixture() -> dict:
    parse_inputs = [
        "https://github.com/o/r/pull/5",
        "https://github.com/o/r/pull/5?diff=split#discussion",
        "(https://github.com/o/r/pull/5),",
        "http://GitHub.com/o/r/pull/0005",
        "https://ghe.example.com/github/org/repo/pull/7",
        "https://user@Host.Example:8443/github/a/b/pull/007?x=1#y",
        "<https://github.com/o/r/pull/12>",
        "https://github.com/o/r/pull/55/",
        "https://github.com/o/r.git/pull/12",
        "https://github.com/O/R.GIT/pull/12",
        "https://github.com/o/r/issues/5",
        "not a url",
        "",
        "https://github.com/o/r/pull/5/extra",
        "https://github.com/o/r/pull/5//",
        "https://github.com//r/pull/5",
        "ftp://github.com/o/r/pull/5",
        "https://github.com/o/r/pull/0",
        "https://github.com/o/r/pull/5.",
        "https://github.com/o/r/pull/5]",
        "https://github.com/o/r/pull/5`",
    ]
    find_inputs = [
        "Opened PR_URL: https://github.com/o/r/pull/5.\n"
        "Also see <https://github.com/o/r/pull/55> and https://github.com/o/r/pull/5 again",
        "no urls here",
        "HTTP://EXAMPLE.COM/a/b/pull/9 and https://example.com/a/b/pull/9#x",
        "xhttps://github.com/o/r/pull/1",
        "https://github.com/o/r/pull/2 https://github.com/o/r/pull/3),",
        "https://github.com/o/r/pull/4' https://github.com/o/r/pull/5\"",
    ]
    merge_cases = [
        {
            "name": "pull 5 and 55 distinct",
            "groups": [[make_link("https://github.com/o/r/pull/5")], [make_link("https://github.com/o/r/pull/55")]],
        },
        {
            "name": "variants collapse earliest",
            "groups": [
                [make_link("https://github.com/o/r/pull/5?foo=1", first_seen_at="2026-01-02T00:00:00+00:00")],
                [make_link("https://github.com/o/r/pull/5#c", first_seen_at="2026-01-01T00:00:00+00:00")],
            ],
        },
        {
            "name": "invalid timestamp keeps left",
            "groups": [
                [make_link("https://github.com/o/r/pull/5", first_seen_at="bad")],
                [make_link("https://github.com/o/r/pull/5", first_seen_at="2026-01-01T00:00:00+00:00")],
            ],
        },
        {
            "name": "number conversions",
            "groups": [
                [
                    make_link("https://github.com/o/r/pull/5", number=5),
                    make_link("https://github.com/o/r/pull/6", number="05"),
                    make_link("https://github.com/o/r/pull/7", number=7.9),
                    make_link("https://github.com/o/r/pull/8", number="abc"),
                    make_link("https://github.com/o/r/pull/9", number=None),
                    make_link("https://github.com/o/r/pull/10", number=""),
                    make_link("https://github.com/o/r/pull/11", number=True),
                ]
            ],
        },
        {
            "name": "merge fields override only when truthy",
            "groups": [
                [
                    make_link(
                        "https://github.com/o/r/pull/5",
                        branch="old",
                        state="open",
                        source="reply",
                        announced=False,
                        extra="dropped",
                    )
                ],
                [
                    {
                        "url": "https://github.com/o/r/pull/5#x",
                        "repo": "",
                        "branch": "new",
                        "state": "",
                        "source": "",
                        "first_seen_at": "2026-01-02T00:00:00+00:00",
                        "announced": "false",
                    }
                ],
            ],
        },
        {
            "name": "truthy fallbacks and skips",
            "groups": [
                [
                    {
                        "url": "https://github.com/o/r/pull/5",
                        "repo": 7,
                        "source": 0,
                        "first_seen_at": "2026-01-01T00:00:00+00:00",
                    },
                    {"url": "not a url"},
                    {"url": ""},
                    "ignored",
                    None,
                ],
                [
                    {
                        "url": "https://github.com/o/r/pull/5",
                        "source": "reply",
                        "first_seen_at": "2026-01-02T00:00:00+00:00",
                    }
                ],
            ],
        },
        {"name": "empty", "groups": [[], []]},
    ]
    secret_envs = [
        {},
        {"GH_TOKEN": "ghp_" + "a" * 30, "GITHUB_TOKEN": "short", "GH_ENTERPRISE_TOKEN": "12345678"},
        {"GITHUB_TOKEN": "custom secret value", "OTHER": "ignored"},
    ]
    redact_cases = [
        {"name": "token shapes", "text": "bad ghp_" + "a" * 25 + " and github_pat_" + "b" * 20 + "_x", "env": {}},
        {"name": "short token shape not matched", "text": "ghp_short github_pat_short", "env": {}},
        {"name": "env override and trim cap", "text": "  " + "x" * 310 + "ghp_" + "c" * 20 + "  ", "env": {"GH_TOKEN": "ghp_" + "c" * 20}},
        {"name": "custom env secret", "text": "oops custom secret value!", "env": {"GITHUB_TOKEN": "custom secret value"}},
        {"name": "empty", "text": "", "env": {}},
        {"name": "github_pat underscores", "text": "github_pat_" + "_" * 10 + "abc" + "d" * 10, "env": {}},
    ]
    canonical_inputs = [
        "🔗 Pull request: https://github.com/o/r/pull/5",
        "see 🔗 pull request:   https://github.com/o/r/pull/55 and more",
        "plain https://github.com/o/r/pull/5",
        "🔗 Pull request:",
        "🔗Pull request:\thttps://github.com/o/r/pull/7\n",
    ]
    remote_inputs = [
        "git@github.com:acme/widget.git",
        "git@github.com:acme/widget",
        "git@ghe.example.com:org/repo.git",
        "https://github.com/acme/widget.git",
        "https://user@GitHub.com/acme/widget.git",
        "ssh://git@github.com:22/acme/widget.git",
        "git@github.com:/acme/widget.git",
        "https://github.com/acme/widget/",
        "https://github.com/only-one",
        "/local/path/repo.git",
        "relative/path/repo.git",
        "github.com:acme/widget.git",
        "",
        "git@github.com:acme/",
    ]
    should_cases = [
        {"name": "never checked", "last_checked_at": None, "now": "2026-01-01T12:00:00+00:00", "interval": 900},
        {"name": "invalid timestamp", "last_checked_at": "not a date", "now": "2026-01-01T12:00:00+00:00", "interval": 900},
        {"name": "not due", "last_checked_at": "2026-01-01T12:00:00+00:00", "now": "2026-01-01T12:01:00+00:00", "interval": 900},
        {"name": "due exactly", "last_checked_at": "2026-01-01T12:00:00+00:00", "now": "2026-01-01T12:15:00+00:00", "interval": 900},
        {"name": "interval zero", "last_checked_at": "2026-01-01T12:00:00+00:00", "now": "2026-01-01T12:00:00+00:00", "interval": 0},
        {"name": "offset parsing", "last_checked_at": "2026-01-01T14:00:00+02:00", "now": "2026-01-01T12:14:59+00:00", "interval": 900},
        {"name": "Z timestamp", "last_checked_at": "2026-01-01T12:00:00Z", "now": "2026-01-01T12:15:00+00:00", "interval": 900},
        {"name": "fractional", "last_checked_at": "2026-01-01T12:00:00.500000+00:00", "now": "2026-01-01T12:15:00+00:00", "interval": 900},
    ]
    sidecar_links = [
        make_link(
            "https://github.com/o/r/pull/5",
            branch="fix/é",
            state="open",
            announced=True,
            first_seen_at="2026-01-01T00:00:00+00:00",
            number=5,
        )
    ]
    sidecars = [
        sidecar_case("load missing", task_id="missing", op="load"),
        sidecar_case("load corrupt", task_id="t3", op="load", initial="{not json"),
        sidecar_case(
            "load legacy bare list",
            task_id="t2",
            op="load",
            initial=json.dumps([
                {
                    "url": "https://github.com/o/r/pull/7",
                    "first_seen_at": "2026-01-01T00:00:00+00:00",
                }
            ]),
        ),
        sidecar_case(
            "load legacy keeps explicit announced",
            task_id="t2b",
            op="load",
            initial=json.dumps([
                {
                    "url": "https://github.com/o/r/pull/7",
                    "announced": False,
                    "first_seen_at": "2026-01-01T00:00:00+00:00",
                }
            ]),
        ),
        sidecar_case(
            "load dict metadata and non-list links",
            task_id="t5",
            op="load",
            initial=json.dumps(
                {
                    "task_id": "ignored",
                    "links": [
                        {
                            "url": "https://github.com/o/r/pull/8",
                            "state": "merged",
                            "first_seen_at": "2026-01-01T00:00:00+00:00",
                        }
                    ],
                    "last_checked_at": "2026-01-01T12:00:00+00:00",
                    "last_error": "boom",
                }
            ),
        ),
        sidecar_case(
            "load wrong metadata types",
            task_id="t6",
            op="load",
            initial=json.dumps({"links": "nope", "last_checked_at": 5, "last_error": ["x"]}),
        ),
        sidecar_case(
            "save_pr_links atomic format",
            task_id="t1",
            op="save_pr_links",
            links=sidecar_links,
        ),
        sidecar_case(
            "save_pr_link_state merge legacy",
            task_id="t4",
            op="save_state",
            initial=json.dumps([{"url": "https://github.com/o/r/pull/7"}]),
            links=[
                make_link(
                    "https://github.com/o/r/pull/7",
                    branch="new",
                    first_seen_at="2025-12-31T00:00:00+00:00",
                    number=8,
                )
            ],
            last_checked_at="2026-01-02T03:04:05+00:00",
            last_error="gh failed",
        ),
        sidecar_case(
            "save_state clears error and preserves checked_at",
            task_id="t7",
            op="save_state",
            initial=json.dumps(
                {
                    "links": [
                        {
                            "url": "https://github.com/o/r/pull/9",
                            "announced": True,
                            "first_seen_at": "2026-01-01T00:00:00+00:00",
                        }
                    ],
                    "last_checked_at": "2026-01-02T00:00:00+00:00",
                    "last_error": "old",
                }
            ),
            links=[],
            last_checked_at=None,
            last_error=None,
        ),
    ]

    fixture: dict = {
        "parse": [
            {"input": text, "expect": pr_links.parse_pr_url(text)}
            for text in parse_inputs
        ],
        "normalize": [
            {"input": text, "expect": pr_links.normalize_pr_url(text)}
            for text in parse_inputs
        ],
        "find": [
            {"input": text, "expect": pr_links.find_pr_urls(text)}
            for text in find_inputs
        ],
        "pr_repo": [
            {"input": text, "expect": pr_links.pr_repo(text)}
            for text in parse_inputs
        ],
        "canonical": [
            {
                "input": text,
                "expect": (
                    match.group(1)
                    if (match := pr_links.CANONICAL_PR_COMMENT_RE.search(text))
                    else None
                ),
            }
            for text in canonical_inputs
        ],
        "merge": [
            {
                "name": case["name"],
                "groups": case["groups"],
                "expect": pr_links.merge_links(*case["groups"]),
            }
            for case in merge_cases
        ],
        "secret_values": [
            {"name": f"env {index}", "env": env, "expect": pr_links._secret_values(env)}
            for index, env in enumerate(secret_envs)
        ],
        "redact": [
            {
                "name": case["name"],
                "text": case["text"],
                "env": case["env"],
                "expect": pr_links._redact(case["text"], case["env"]),
            }
            for case in redact_cases
        ],
        "parse_remote": [
            {"input": text, "expect": pr_links._parse_remote_url(text)}
            for text in remote_inputs
        ],
        "should_sync": [
            {
                "name": case["name"],
                "last_checked_at": case["last_checked_at"],
                "now": case["now"],
                "interval": case["interval"],
                "expect": pr_links.should_sync(
                    "t1",
                    now=datetime.fromisoformat(case["now"]),
                    interval=case["interval"],
                    state={"last_checked_at": case["last_checked_at"]},
                ),
            }
            for case in should_cases
        ],
        "sidecar": sidecars,
    }
    return fixture


def diff_values(left, right, path: str = "$") -> list[str]:
    if type(left) is not type(right):
        return [f"{path}: type {type(left).__name__} != {type(right).__name__}"]
    if isinstance(left, dict):
        diffs = []
        left_keys = list(left.keys())
        right_keys = list(right.keys())
        if left_keys != right_keys:
            diffs.append(f"{path}: keys {left_keys!r} != {right_keys!r}")
        for key in left_keys:
            if key in right:
                diffs.extend(diff_values(left[key], right[key], f"{path}.{key}"))
        return diffs
    if isinstance(left, list):
        if len(left) != len(right):
            return [f"{path}: len {len(left)} != {len(right)}"]
        diffs = []
        for index, (a, b) in enumerate(zip(left, right)):
            diffs.extend(diff_values(a, b, f"{path}[{index}]"))
        return diffs
    if left != right:
        return [f"{path}: {left!r} != {right!r}"]
    return []


def run_rust() -> int:
    manifest = ROOT / "rust" / "Cargo.toml"
    proc = subprocess.run(
        [
            "cargo",
            "test",
            "--manifest-path",
            str(manifest),
            "--test",
            "pr_links",
            "fixture_matches_python",
            "--",
            "--exact",
        ]
    )
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", action="store_true", help="rewrite fixture")
    parser.add_argument("--python-only", action="store_true", help="skip cargo test")
    args = parser.parse_args(argv)

    try:
        live = build_fixture()
    except Exception as exc:  # noqa: BLE001
        print(f"pr_links_parity: python oracle failed: {exc}", file=sys.stderr)
        return 2

    if args.capture:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(
            json.dumps(live, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"pr_links_parity: captured {FIXTURE.relative_to(ROOT)}")
    elif FIXTURE.is_file():
        stored = json.loads(FIXTURE.read_text(encoding="utf-8"))
        diffs = diff_values(live, stored)
        if diffs:
            print("pr_links_parity: fixture stale vs Python oracle:")
            for line in diffs[:20]:
                print(f"  {line}")
            return 1
    else:
        print(f"pr_links_parity: fixture missing: {FIXTURE}", file=sys.stderr)
        return 2

    counts = sum(
        len(live[key])
        for key in ("parse", "normalize", "find", "pr_repo", "canonical", "merge", "redact", "secret_values", "parse_remote", "should_sync", "sidecar")
    )
    if args.python_only:
        print(f"pr_links parity: {counts}/{counts} python fixture cases OK (python-only)")
        return 0
    code = run_rust()
    if code != 0:
        print(f"pr_links_parity: Rust fixture parity failed (exit {code})", file=sys.stderr)
        return 1
    print(f"pr_links parity: {counts}/{counts} cases OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
