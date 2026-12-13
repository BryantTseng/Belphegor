#!/usr/bin/env python3
"""Shadow diff monitor: send every frozen request to both backends and diff.

Reads the golden corpus for the request list (method + path), fetches the same
request from the live Python bridge (``--base-url``) and from ``belphegord``
(``--shadow-url``), and compares status, the frozen header subset, the ordered
key structure, and the normalized JSON body with :mod:`check_parity`. Nothing
is written except the diff log; both servers are only ever read.

    python3 tools/parity/shadow.py --base-url http://127.0.0.1:8787 \
        --shadow-url http://127.0.0.1:8788 --once

Exit codes: 0 when every endpoint matches, 1 when any endpoint differs or a
request fails, 2 when the shadow side is unreachable (all shadow requests
failed at the connection level). Without ``--once`` it cycles every
``--interval`` seconds until SIGINT and exits 0.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import check_parity  # noqa: E402  (shares normalize/compare and the goldens)

DEFAULT_INTERVAL = 30.0
DEFAULT_TIMEOUT = 5.0
DEFAULT_LOG = "-"


class FetchError(Exception):
    """A request that never produced a response (connection level)."""


def fetch(base_url: str, request: dict, timeout: float) -> dict:
    """Fetch one golden request and return a comparable response.

    HTTP error statuses are responses, not failures. A non-JSON body keeps the
    status/headers and records why it could not be parsed.
    """
    url = urllib.parse.urljoin(
        base_url.rstrip("/") + "/", request["path"].lstrip("/")
    )
    req = urllib.request.Request(
        url, method=request["method"], headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            headers_in = response.headers
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers_in = exc.headers if exc.headers else {}
        body = exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise FetchError(str(getattr(exc, "reason", exc))) from exc

    headers = {name: headers_in.get(name, "") for name in check_parity.HEADER_SUBSET}
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        return {
            "status": status,
            "headers": headers,
            "body": None,
            "key_order": [],
            "invalid": f"{exc}: {body[:200]!r}",
        }
    return {
        "status": status,
        "headers": headers,
        "body": check_parity.normalize(payload),
        "key_order": check_parity.key_order(payload),
        "invalid": None,
    }


def diff_responses(expected: dict, actual: dict) -> list[str]:
    """Diff two :func:`fetch` responses: status, headers, key order, body."""
    diffs: list[str] = []
    if expected["status"] != actual["status"]:
        diffs.append(f"$.status: {expected['status']!r} != {actual['status']!r}")
    for name in check_parity.HEADER_SUBSET:
        left = expected["headers"].get(name, "")
        right = actual["headers"].get(name, "")
        if check_parity._header(left) != check_parity._header(right):
            diffs.append(f"diff: header {name}: {left!r} != {right!r}")
    if expected["invalid"] or actual["invalid"]:
        for side, response in (("python", expected), ("shadow", actual)):
            if response["invalid"]:
                diffs.append(f"diff: {side} body is not JSON: {response['invalid']}")
        return diffs
    diffs.extend(
        check_parity.compare_key_order(expected["key_order"], actual["key_order"])
    )
    diffs.extend(check_parity.compare(expected["body"], actual["body"]))
    return diffs


def check_cycle(
    goldens: list[dict],
    base_url: str,
    shadow_url: str,
    timeout: float,
    stream,
) -> dict:
    """Run one shadow cycle over every golden request; return the counters."""
    stats = {"ok": 0, "diff": 0, "error": 0, "shadow_failed": 0}
    for golden in goldens:
        path = golden["request"]["path"]
        responses: dict[str, dict] = {}
        for side, url in (("python", base_url), ("shadow", shadow_url)):
            try:
                responses[side] = fetch(url, golden["request"], timeout)
            except FetchError as exc:
                stats["error"] += 1
                if side == "shadow":
                    stats["shadow_failed"] += 1
                print(f"ERROR {side} {path}: {exc}", file=stream)
        if len(responses) < 2:
            continue
        diffs = diff_responses(responses["python"], responses["shadow"])
        if diffs:
            stats["diff"] += 1
            print(f"DIFF {path}", file=stream)
            print("\n".join(f"  {line}" for line in diffs), file=stream)
        else:
            stats["ok"] += 1
            print(f"OK {path}", file=stream)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(
        f"{stamp} cycle: {stats['ok']} OK, {stats['diff']} DIFF, "
        f"{stats['error']} ERROR ({len(goldens)} endpoints)",
        file=stream,
    )
    return stats


def exit_code(stats: dict, total: int) -> int:
    """0 clean, 1 any diff/error, 2 when nothing on the shadow side answered."""
    if total and stats["shadow_failed"] == total:
        return 2
    if stats["diff"] or stats["error"]:
        return 1
    return 0


def load_goldens(goldens_dir: Path) -> list[dict]:
    goldens: list[dict] = []
    for path in sorted(goldens_dir.glob("*.json")):
        golden = json.loads(path.read_text(encoding="utf-8"))
        goldens.append(golden)
    return goldens


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Diff the frozen golden requests between the live Python bridge and "
            "belphegord. Exit 0 clean, 1 on any diff/error, 2 when the shadow "
            "side is unreachable."
        )
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BELPHEGOR_PARITY_URL"),
        help="Python server root (default: BELPHEGOR_PARITY_URL)",
    )
    parser.add_argument("--shadow-url", required=True, help="Rust server root")
    parser.add_argument(
        "--goldens",
        type=Path,
        default=check_parity.DEFAULT_GOLDENS,
        help="golden directory (request list)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="seconds between cycles (default: 30)",
    )
    parser.add_argument(
        "--once", action="store_true", help="run one cycle and exit (for CI)"
    )
    parser.add_argument(
        "--log",
        default=DEFAULT_LOG,
        help="append the diff log here instead of stdout (default: stdout)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="per-request seconds (default: 5)",
    )
    args = parser.parse_args(argv)
    if not args.base_url:
        parser.error("--base-url (or BELPHEGOR_PARITY_URL) is required")

    goldens = load_goldens(args.goldens)
    if not goldens:
        print(f"ERROR goldens {args.goldens}: no golden files", file=sys.stderr)
        return 1

    stream = sys.stdout
    if args.log != DEFAULT_LOG:
        try:
            stream = open(args.log, "a", encoding="utf-8")
        except OSError as exc:
            print(f"ERROR log {args.log}: {exc}", file=sys.stderr)
            return 1

    def run() -> dict:
        stats = check_cycle(goldens, args.base_url, args.shadow_url, args.timeout, stream)
        stream.flush()
        return stats

    try:
        if args.once:
            stats = run()
            return exit_code(stats, len(goldens))
        try:
            while True:
                run()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0
    finally:
        if stream is not sys.stdout:
            stream.close()


if __name__ == "__main__":
    raise SystemExit(main())
