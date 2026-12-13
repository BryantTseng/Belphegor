#!/usr/bin/env python3
"""Replay the frozen board-API goldens against any Belphegor base URL.

The goldens under ``tools/parity/goldens/`` are captured from the Python
server (``capture_goldens.py``). This checker sends each request to
``--base-url``, applies the single volatile masker (:func:`normalize`) to both
sides, and compares status, content type, and the parsed JSON structurally.

Exit code 0 means every golden matches; 1 means at least one diff or request
failure.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_GOLDENS = Path(__file__).resolve().parent / "goldens"
DEFAULT_TIMEOUT = 10.0

# --- volatile masks (the only allowed normalization) -------------------------

_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_BUILD_RE = re.compile(r"\+build\.[0-9A-Za-z.-]+")
_TEMP_PATH_RE = re.compile(r"/(?:tmp|var/folders|private/var/folders)/\S*")

# Values that are unique per run/session or rebuilt bundle, never per contract.
_VOLATILE_KEYS = {"build_id", "run_id", "session_id"}

TIMESTAMP_MASK = "<timestamp>"
BUILD_MASK = "<build>"
TEMP_PATH_MASK = "<tmp-path>"
ID_MASK = "<id>"


def _normalize_string(value: str) -> str:
    if _TIMESTAMP_RE.match(value):
        return TIMESTAMP_MASK
    value = _BUILD_RE.sub(BUILD_MASK, value)
    return _TEMP_PATH_RE.sub(TEMP_PATH_MASK, value)


def normalize(value):
    """Mask volatile values only: timestamps, build metadata, temp paths, ids."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in _VOLATILE_KEYS and item not in (None, ""):
                out[key] = ID_MASK
            else:
                out[key] = normalize(item)
        return out
    if isinstance(value, list):
        return [normalize(item) for item in value]
    if isinstance(value, str):
        return _normalize_string(value)
    return value


# --- comparison --------------------------------------------------------------


def _walk(expected, actual, path: str, out: list[str]) -> None:
    if type(expected) is not type(actual):
        out.append(f"{path}: {expected!r} != {actual!r}")
        return
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            sub = f"{path}.{key}"
            if key not in actual:
                out.append(f"{sub}: missing on target")
            elif key not in expected:
                out.append(f"{sub}: unexpected on target")
            else:
                _walk(expected[key], actual[key], sub, out)
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            out.append(f"{path}: length {len(expected)} != {len(actual)}")
        for index, (left, right) in enumerate(zip(expected, actual)):
            _walk(left, right, f"{path}[{index}]", out)
    elif expected != actual:
        out.append(f"{path}: {expected!r} != {actual!r}")


def _pretty(value) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False)


def compare(expected, actual) -> list[str]:
    """Return a list of compact diff lines; an empty list means parity (OK)."""
    diffs: list[str] = []
    _walk(expected, actual, "$", diffs)
    if diffs:
        diffs.extend(
            difflib.unified_diff(
                _pretty(expected).splitlines(),
                _pretty(actual).splitlines(),
                fromfile="golden",
                tofile="target",
                lineterm="",
                n=2,
            )
        )
    return diffs


def _content_type(value: str | None) -> str:
    return " ".join(str(value or "").lower().split())


def check_golden(
    base_url: str, golden: dict, *, timeout: float = DEFAULT_TIMEOUT
) -> list[str]:
    """Fetch one golden's request and diff status, content type, and body."""
    request = golden["request"]
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", request["path"].lstrip("/"))
    req = urllib.request.Request(
        url, method=request["method"], headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            content_type = response.headers.get("Content-Type", "")
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        body = exc.read()
    except (urllib.error.URLError, OSError) as exc:
        return [f"request failed: {exc}"]

    diffs: list[str] = []
    if status != golden["status"]:
        diffs.append(f"$.status: {golden['status']!r} != {status!r}")
    if _content_type(content_type) != _content_type(golden["content_type"]):
        diffs.append(
            f"$.content_type: {golden['content_type']!r} != {content_type!r}"
        )
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        return diffs + [f"body is not JSON: {exc}: {body[:200]!r}"]
    diffs.extend(compare(golden["body"], normalize(payload)))
    return diffs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the frozen board-API goldens against a base URL."
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BELPHEGOR_PARITY_URL"),
        help="server root (default: BELPHEGOR_PARITY_URL)",
    )
    parser.add_argument(
        "--goldens", type=Path, default=DEFAULT_GOLDENS, help="golden directory"
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request seconds"
    )
    args = parser.parse_args(argv)
    if not args.base_url:
        parser.error("--base-url (or BELPHEGOR_PARITY_URL) is required")

    files = sorted(args.goldens.glob("*.json"))
    if not files:
        print(f"DIFF {args.goldens}: no golden files", file=sys.stderr)
        return 1

    failed = 0
    for path in files:
        try:
            golden = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"DIFF {path.name}: unreadable golden: {exc}")
            failed += 1
            continue
        diffs = check_golden(args.base_url, golden, timeout=args.timeout)
        if diffs:
            failed += 1
            print(f"DIFF {path.name}")
            for line in diffs:
                print(f"  {line}")
        else:
            print(f"OK {path.name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
