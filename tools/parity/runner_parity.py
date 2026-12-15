#!/usr/bin/env python3
"""Run the Phase 3 runner parity checks.

Wraps the fixture checks and the Rust runner integration suite:

    python3 tools/parity/runner_parity.py

Exit codes: 0 clean, 1 any check failed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

CHECKS = [
    ("journal fixture", [sys.executable, str(HERE / "journal_parity.py"), "--check"]),
    ("transcript fixture", [sys.executable, str(HERE / "transcript_parity.py"), "--check"]),
    ("runner tests", ["cargo", "test", "--test", "runner"], ROOT / "rust"),
]


def main() -> int:
    failed = []
    for check in CHECKS:
        name, command = check[0], check[1]
        cwd = check[2] if len(check) > 2 else ROOT
        print(f"== {name}: {' '.join(command)}", flush=True)
        result = subprocess.run(command, cwd=cwd)
        if result.returncode != 0:
            failed.append(name)
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
