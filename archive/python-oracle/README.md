# Python oracle archive (one release)

This directory holds the retired Python test suite and parity tooling from the
Phase 5 backend removal. The `belphegord` Rust daemon now owns serving, so the
Python modules these tests imported no longer exist in this tree.

- **Policy:** keep this archive for one release as the frozen behavioral oracle
  (tracked by backlog card `1797339465509551571`), then remove it in a follow-up
  cleanup if no rollback or forensics need remains.
- **Rollback source:** tag `python-oracle-final` (`19bc0f9`, the last
  Python-serving main merge, PR #180, before PR #181 moved serving to Rust)
  restores the complete old Python tree and old `install.sh`/unit (which uses
  `uv run bridge.py`).
- **How to run the oracle:** check out `python-oracle-final` in a separate
  worktree, then overlay `archive/python-oracle/tests/` as its `tests/` and
  `archive/python-oracle/tools/parity/` as its `tools/parity/`; run
  `python3 -m unittest discover -s tests -q` there. It cannot run from the
  current tree because the Python production modules are intentionally gone.
- **Current coverage:** Rust tests (`cd rust && cargo test`), frontend tests
  (`cd frontend && npm test`), and the checked-in fixtures under
  `rust/tests/fixtures/` own current coverage. See
  `docs/backend-migration/python-test-mapping.md` for per-file mapping.
