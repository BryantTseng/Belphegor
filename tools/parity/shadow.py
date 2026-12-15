#!/usr/bin/env python3
"""Shadow diff monitor: send every frozen request to both backends and diff.

Reads the golden corpus for the request list (method + path), fetches the same
request from the live Python bridge (``--base-url``) and from ``belphegord``
(``--shadow-url``), and compares status, the frozen header subset, the ordered
key structure, and the normalized JSON body with :mod:`check_parity`. Nothing
is written except the diff log; both servers are only ever read.

    python3 tools/parity/shadow.py --base-url http://127.0.0.1:8787 \
        --shadow-url http://127.0.0.1:8788 --once

Exit codes: 0 when every endpoint matches, 1 when any endpoint differs, is
vacuous (a non-2xx pair proves nothing), or a request fails, 2 only when the
base side answered and every shadow request failed at the connection level.
Without ``--once`` it cycles every ``--interval`` seconds until SIGINT and
exits 0.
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
BODY_DUMP_LIMIT = 2000


class FetchError(Exception):
    """A request that never produced a response (connection level)."""


class GoldenError(Exception):
    """A golden file that cannot be replayed safely."""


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

    return comparable_response(status, headers_in, body)


def comparable_response(status: int, headers_in, body: bytes) -> dict:
    """Build the comparable response dict from raw status/headers/body bytes."""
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
    diffs.extend(
        _truncate_body_dump(check_parity.compare(expected["body"], actual["body"]))
    )
    return diffs


def _truncate_body_dump(diffs: list[str]) -> list[str]:
    """Keep the compact key-path lines, cap the pretty body dump per diff."""
    start = next((i for i, line in enumerate(diffs) if line.startswith("---")), None)
    if start is None:
        return diffs
    dump = "\n".join(diffs[start:])
    if len(dump) <= BODY_DUMP_LIMIT:
        return diffs
    return diffs[:start] + dump[:BODY_DUMP_LIMIT].splitlines() + ["…truncated"]


def check_cycle(
    goldens: list[dict],
    base_url: str,
    shadow_url: str,
    timeout: float,
    stream,
) -> dict:
    """Run one shadow cycle over every golden request; return the counters."""
    stats = {
        "ok": 0,
        "diff": 0,
        "vacuous": 0,
        "error": 0,
        "shadow_failed": 0,
        "base_answered": 0,
    }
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
            else:
                if side == "python":
                    stats["base_answered"] += 1
        if len(responses) < 2:
            continue
        left = responses["python"]
        right = responses["shadow"]
        statuses = (left["status"], right["status"])
        diffs = diff_responses(left, right)
        # A non-2xx pair (fixture ids on a live board, an error route) is not
        # parity evidence: both sides can agree on 400 while proving nothing.
        if any(status >= 400 for status in statuses) or (
            statuses[0] == statuses[1] and not 200 <= statuses[0] < 300
        ):
            stats["vacuous"] += 1
            print(
                f"VACUOUS {path} (python {statuses[0]}, shadow {statuses[1]})",
                file=stream,
            )
            if diffs:
                print("\n".join(f"  {line}" for line in diffs), file=stream)
        elif diffs:
            stats["diff"] += 1
            print(f"DIFF {path}", file=stream)
            print("\n".join(f"  {line}" for line in diffs), file=stream)
        else:
            stats["ok"] += 1
            print(f"OK {path}", file=stream)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(
        f"{stamp} cycle: {stats['ok']} OK, {stats['diff']} DIFF, "
        f"{stats['error']} ERROR, {stats['vacuous']} VACUOUS "
        f"({len(goldens)} endpoints)",
        file=stream,
    )
    if goldens and not stats["base_answered"]:
        print(
            f"ERROR base unreachable: no request answered on {base_url}",
            file=stream,
        )
    return stats


def exit_code(stats: dict, total: int) -> int:
    """0 clean, 1 any diff/error/vacuous, 2 only when the base answered and
    every shadow request failed to connect."""
    if total and stats["shadow_failed"] == total and stats["base_answered"]:
        return 2
    if stats["diff"] or stats["vacuous"] or stats["error"]:
        return 1
    return 0


def load_goldens(goldens_dir: Path) -> list[dict]:
    """Load and validate the corpus; a bad file aborts the run, never a write."""
    goldens: list[dict] = []
    for path in sorted(goldens_dir.glob("*.json")):
        try:
            golden = json.loads(path.read_text(encoding="utf-8"))
            method = golden["request"]["method"]
            request_path = golden["request"]["path"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise GoldenError(f"{path}: {exc}") from exc
        if not isinstance(request_path, str) or not request_path.strip():
            raise GoldenError(f"{path}: request path {request_path!r} is not allowed")
        if method != "GET":
            raise GoldenError(f"{path}: method {method} is not allowed")
        goldens.append(golden)
    return goldens


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Diff the frozen golden requests between the live Python bridge and "
            "belphegord. Exit 0 clean, 1 on any diff/error/vacuous endpoint, 2 "
            "only when the base answered and the shadow side is unreachable."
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
    if args.interval <= 0:
        parser.error("--interval must be > 0")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")

    try:
        goldens = load_goldens(args.goldens)
    except GoldenError as exc:
        print(f"ERROR goldens {exc}", file=sys.stderr)
        return 1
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
