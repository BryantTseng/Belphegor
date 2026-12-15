# Python test mapping

Tracks Python tests moved out of `tests/` during the backend migration and
where their coverage lives now. Integrator: extend the table below in place;
keep this section structure so concurrent adds merge cleanly.

## Retired / moved tests

| Original test | Disposition | Replacement / owner | Reason |
| --- | --- | --- | --- |
| `tests/test_board_cli.py` | Archived unchanged at `archive/python-oracle/tests/test_board_cli.py` | HTTP API board contract + `rust/tests/http.rs` coverage | Agent-facing CLI `scripts/belphegor.py` retired; agents operate the board over the HTTP API. |
