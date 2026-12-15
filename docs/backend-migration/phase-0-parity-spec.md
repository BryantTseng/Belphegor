# Phase 0 — Backend parity spec (Python -> Rust + axum)

Status: direction approved by the user (Rust + axum). This document is the
frozen historical Phase 0 spec (documentation only; no production code, tests,
config, README, commit, or push at that time). Phase 5 deployment switch is in
progress: `install.sh`, `belphegor.service`, and `run.sh` now build and run the
Rust `belphegord` daemon, and `belphegord --init-config` bootstraps config.
The legacy Python production tree has been removed (Phase 5 removal slice
complete); the archived oracle tests/tools were removed after their one-release
cycle, and nothing Python serves.
Everything below describes the Phase 0 starting point, not current state.

Rollback note (Phase 5): the previous Python deployment is restorable from the
historical tag `python-oracle-final` (commit `19bc0f9`, the last Python-serving
main merge, PR #180, before PR #181 moved serving to Rust), which remains in git
history, by checking out that tag and re-running its old Python
`install.sh`/unit (it uses `uv run bridge.py`), reinstalling the systemd user
unit. The archived oracle was removed after its one-release cycle.

Companion reference: `docs/backend-migration/contract-inventory.md` (cited as
"inventory §N"). All current-behavior claims there carry `path:line` evidence.

## TL;DR

Phase 0 delivers a frozen contract, a captured golden corpus, a parity harness,
and a Rust skeleton that only runs the harness — zero production behavior moves.
The Python suite stays the oracle and the default backend.

This document defines Phase 0; this run delivers only the documents. The harness,
corpus, and skeleton are Phase 0 work products from later cards.

Phase 0 does not port any route, table, provider, or runner logic. It does not
change `bridge.py`, `install.sh`, the systemd unit, `config.toml`, or the React
frontend.

A reader proves Phase 0 worked by: (1) `python3 -m unittest discover -s tests -q`
still green; (2) `cargo test` green for the skeleton and harness crates; (3) the
parity harness replays the captured corpus against Python and Rust and reports
zero unexplained diffs; (4) `git diff` touches only `docs/`, `parity/`, and the
new `rust/` workspace; (5) `BELPHEGOR_BACKEND` is still absent from the
production path, so Python remains the only serving backend.

## Decision record

| Option | Decision | Reason |
| --- | --- | --- |
| Rust + axum + tokio | Chosen | Small, explicit router; tower ecosystem covers static files, tracing, and middleware; tokio gives process supervision, signals, and spawn_blocking for a sync SQLite driver. |
| actix-web | Rejected | Actor runtime and its own `System` add a second concurrency model beside tokio for no contract benefit. |
| poem / salvo / warp | Rejected | Smaller ecosystems or filter-style routing that makes a 39-route table harder to audit against the golden corpus. |
| rocket | Rejected | Macro-heavy routing and a batteries-included posture we do not need for a local single-user bridge. |
| Loco | Rejected | Opinionated Rails-like scaffolding would impose structure the existing modules do not have. |

The risk is not the framework. It is contract fidelity: byte-level JSON/HTML,
SSE timing, process-group kills, SQLite file compatibility, and HMAC formats.
Framework choice changes no route, key, or status code.

## Target architecture

One binary, `belphegord`, replacing `uv run bridge.py`. It links the same
modules as libraries and also ships `belphegor` (the board CLI) and a parity
harness binary (`belphegor-parity`) that is not installed in production.

`AppState` is a single `Arc<AppState>` cloned into the router:

| Field | Type (conceptual) | Owns |
| --- | --- | --- |
| `config` | immutable snapshot + reload channel | resolved env-style config, paths, constants |
| `board` | SQLite pool | connections, WAL settings, schema version |
| `jobs` | per-card queues + semaphore | run slots, queued items, claims |
| `procs` | registry keyed by card id | child process groups, containers |
| `cancel` / `steer` | maps keyed by card id | cancel reason, queued steering entries |
| `live` | in-memory transcript store | subscribers, seq base `10**12` |
| `journal` | filesystem writer | `events.jsonl`, `meta.json` |
| `shutdown` / `force` | tokens | graceful drain, force stop |

Blocking SQLite stays synchronous: `rusqlite` calls run inside
`tokio::task::spawn_blocking` on a small hand-rolled pool of per-worker
connections (mirroring today's per-thread connections), with the same
`busy_timeout=5000`, `foreign_keys=ON`, and `journal_mode=WAL`. No async SQLite
driver, so transaction boundaries (`BEGIN IMMEDIATE`) stay identical.

All `src/...` paths below live under the `rust/` workspace.

| Python module | Rust module | Responsibility |
| --- | --- | --- |
| `bridge.py`, `belphegor/main.py` | `src/main.rs`, `src/runtime.rs` | entrypoint, signals, reload exit 3, provider setup |
| `belphegor/web/server.py` | `src/http/` | 39 API handlers, pages, static, SSE, webhook |
| `console/` + `ui_backend/` | `src/console/`, `src/webui/` | page shells, static resolution, settings/logs/tasks/pricing endpoints |
| `providers/sqlite.py` | `src/board/sqlite/` | schema, CRUD, attachments, seed/purge |
| `belphegor/kanban.py` | `src/board/service.rs` | snapshot cache, active flags, card actions, delete purge |
| `belphegor/runner.py`, `jobs.py`, `routing.py`, `task_model.py`, `agent_output.py`, `prompt_build.py` | `src/runner/` | dispatch, queue/slots, routing, reply parsing, prompt assembly |
| `providers/claude.py` | `src/providers/claude/` | CLI spawn, stream-json parse, auditor, subagent extraction |
| `providers/opencode.py`, `opencode_live.py` | `src/providers/opencode/` | CLI spawn, loopback server, SSE client, export |
| `providers/streaming.py`, `common.py` | `src/process/` | process groups, timeouts, kill escalation, registry |
| `belphegor/run_events.py`, `liveness.py` | `src/journal/` | journal writes, run listing, live detection |
| `belphegor/activity.py`, `live_transcript.py` | `src/activity/` | transcript readers, subagent tree, live deltas |
| `report/`, `belphegor/reports.py` | `src/reports/` | report store, Q&A, HTML page |
| `belphegor/approvals.py`, `intake.py` | `src/approvals/` | signed links, access/proceed/setup pages |
| `belphegor/audit.py` | `src/audit/` | auditor run, verdict/flags, cost |
| `belphegor/workspace.py` | `src/workspace/` | repos, worktrees, branches, git |
| `config.py`, `settings_schema.py`, `prompts.py`, `agent_prompts.py` | `src/config/`, `src/prompts/` | TOML, validation, restart keys, prompt units |
| `belphegor/verification.py` | `src/verification/` | tree hash, receipt sign/verify |
| `version.py`, `build_info.py` | `src/build/` | version string, bundle build id |
| `tools/` | `src/tools/` | gh/azure/aws access tools |
| `scripts/belphegor.py` | — (retired; agents use HTTP API + `skills/belphegor/SKILL.md`) | historical agent-facing CLI; `src/bin/belphegor.rs` not ported |

## Rust stack

| Crate | Purpose | Why |
| --- | --- | --- |
| `tokio` | async runtime, signals, `spawn_blocking` | process supervision and blocking SQLite without a second runtime |
| `axum` | HTTP router, extractors, SSE | explicit route table matching inventory §1.3 |
| `tower` / `tower-http` | middleware, static files, tracing, timeouts | `ServeDir`-style static handling; no compression on SSE/attachments |
| `hyper` | HTTP/1.1 server/client primitives | axum's transport; keep-alive/`Connection: close` control |
| `serde` / `serde_json` | JSON bodies and journals | field order via structs; `to_string` compact for SSE |
| `rusqlite` (bundled) | SQLite board | bundled build removes system-SQLite drift |
| `tokio::process` | child agents | own process group + piped stdout |
| `rustix` (or `nix`) | `killpg`, SIGTERM/SIGKILL | process-group kill semantics (inventory §3.3) |
| `reqwest` + `reqwest-eventsource` | OpenCode loopback client | Basic-auth SSE consumption |
| `hmac` + `sha2` + `subtle` | signed links, receipts, tree hash | constant-time compare, same HMAC-SHA256 formats |
| `toml` | config read/write | section order and native types |
| `tracing` + `tracing-subscriber` | logs | structured fields instead of f-string logs |
| `uuid` | session/run ids | 4/7 variants as needed |
| `base64` | Basic auth header | OpenCode password header |
| `mime_guess` | static + attachment MIME | same suffix mapping; magic-byte sniffing stays hand-written |
| `insta` (dev) | golden snapshots | JSON/HTML/SSE corpus |
| `axum-test` or `tower::ServiceExt` (dev) | in-process requests | no sockets for API tests |
| `tempfile` (dev) | DB/worktree fixtures | isolated SQLite and repo copies |

No LLM framework. The agent integration is process supervision plus JSONL/SSE
parsing; nothing in the stack knows about models or prompts.

## Frozen contracts

| Contract | Inventory section | Frozen surface |
| --- | --- | --- |
| HTTP routes, status codes, JSON keys | §1 | method, path, request keys, response keys, error mapping; 1 MiB JSON body cap on normal `POST`s, but `/api/settings`, `/api/boards`, `/api/service` and `/api/tasks/delete` read the body uncapped (inventory §6 item 5); cross-origin `403` on native-board writes only, not on the settings/prompts/boards/service/tasks routes (inventory §6 item 6) |
| SSE frames and timing | §1.4 | event names, compact JSON, 15 s ping, close semantics |
| Attachment MIME/CSP/disposition | §1.5 | inline vs download matrix, headers |
| SQLite schema and pragmas | §2.1 | 11 tables, 12 indexes, WAL, `BEGIN IMMEDIATE`, id format |
| Journal events | §2.2 | 5 event types, envelope fields, file layout/modes |
| Report and Q&A store | §2.3 | filenames, keys, six actions |
| Signed links | §2.4 | signed message strings, 32-hex truncation |
| Verification receipt | §2.5 | canonical JSON, HMAC, 12-hex tree |
| Version/build identity | §2.6 | `+build.<count>.<sha>[.dirty]`, bundle id |
| Agent CLI and env | §3.1-3.2 | binaries, flags, session id rules |
| Cancel/steer timing | §3.3-3.4 | two consumption points, 5 s grace, one steer |
| Config keys and semantics | §4 | defaults, validation, restart list |
| Board CLI | §5 | subcommands, guardrails, output |

Rule: changing any frozen item requires (a) a schema or route version bump in
the same change, and (b) a card describing the change. Parity goldens are
regenerated only with such a card; a silent golden update is a failed review.

## Phased plan

Effort is an estimate, not a commitment.

### Phase 0 — Goldens, harness, contract tests (1-2 weeks)

- Scope: freeze this spec, capture golden JSON/HTML/SSE, build the harness,
  create the Rust workspace with a health-only binary and `AppState` skeleton.
- Exit criteria: Python suite green; harness green against Python twice
  (self-check); `cargo test` green; corpus covers every route in inventory
  §1.3, all five journal event types, all four signed-link kinds, and all
  attachment MIME branches; no production Python change.
- Route gates: corpus also covers inventory §1.2 — the `/` and `/board*` 302s
  to `/kanban`, plus `/static/*` and the four icon aliases served with
  `Cache-Control: no-cache` (traversal, encoded separators and missing files
  are all 404).
- Rollback: delete `docs/backend-migration/`, `parity/`, `rust/`. Nothing else
  changed.
- Stays Python: everything.

### Phase 1 — Read-only board API (2-3 weeks)

- Scope: `GET` board routes, config/status/health, console pages and static in
  Rust, behind `BELPHEGOR_BACKEND=rust` in shadow mode: Python still serves,
  Rust receives the same request, and a dual-run diff log records status,
  selected headers, and normalized bodies.
- Exit criteria: 7 consecutive days of zero unexplained diffs on a live board;
  SQLite read compatibility test opens the same DB copy with both; SSE fixture
  replay byte-identical.
- Rollback: unset the flag; Rust process exits unused.
- Stays Python: writes, runner, providers, audit, reports, approvals.

### Phase 2 — Writes (3-5 weeks)

- Scope: card/comment/label/checklist/attachment/board writes, delete purge,
  link add/remove, move/positions, upload/download, cache invalidation.
- Exit criteria: write corpus green; a scripted sequence (create -> comment ->
  move -> upload -> delete) produces identical DB rows and identical responses;
  Python reopens the Rust-written DB and reads the same snapshots.
- Rollback: flag off; Python writes remain authoritative.
- Stays Python: runner loop, providers, audit, reports, approvals.

### Phase 3 — Runner and providers (4-6 weeks)

- Scope: job queues/slots, spawn/stream/steer/stop, journal, liveness, routing,
  Claude and OpenCode adapters, OpenCode live SSE, transcript readers.
- Exit criteria: interrupt semantics parity (kill group, 5 s escalation, steer
  exactly once, stop drains queue), transcript fixture replay, fake-child kill
  tests green, Python runner still the default path.
- Rollback: flag off; active runs are drained before switching.
- Stays Python: audit, reports, approvals, console endpoints.

### Phase 4 — Audit, approvals, reports, console, version (3-4 weeks)

- Scope: auditor run and flags, signed access/proceed/setup/report pages, Q&A
  actions, report store, remaining webui endpoints, version/build identity,
  webhook catch-all.
- Exit criteria: Python-generated links verify in Rust and Rust-generated links
  verify in Python; receipt cross-check passes; every page HTML snapshot
  matches the shared shell; `/health` and `/api/status` identical modulo uptime.
- Webhook gate: the unmatched-POST catch-all returns 401 bad signature, 400
  parse failure, 503 while shutting down, 200 otherwise, and enqueues only a
  non-bot `task.comment.created` (inventory §6 item 20).
- Rollback: flag off; Python serves the affected routes.
- Stays Python: the default-serving path; the flag is still off.

### Phase 5 — Default switch and removal (2-3 weeks)

- Scope: make `belphegord` the default, port the board CLI, rewrite
  `install.sh`, the systemd unit, `run.sh`, README/AGENTS references, delete
  Python production code (tests move to the parity suite or are retired with a
  recorded mapping).
- Exit criteria: one full release cycle on Rust only; install from scratch on a
  clean machine; no Python runtime dependency for serving; rollback tag exists.
- Rollback: keep the last Python tag installable for one release; restore by
  checking out that tag and reinstalling the unit.
- Stays Python: nothing in production; the Python suite is archived as the
  oracle for one release.

## Parity harness design

| Component | Design |
| --- | --- |
| Golden capture | Seed a synthetic SQLite DB and task tree; run the Python server on a loopback port; for every inventory §1.3 route, record method, path, request body, status, a header subset (`Content-Type`, `Cache-Control`, `Content-Disposition`, `X-Content-Type-Options`, `Content-Security-Policy`), and body bytes. Replay every write golden once more with a foreign `Origin` header so the selective `403` (inventory §6 item 6) is frozen. |
| Volatile masking | Mask by JSON path and header name: timestamps, ids, uptime, versions, absolute paths, `build_id`, and `pricing`. The mask list is the only allowed normalization; both implementations use the same masker. |
| HTML snapshots | Store page bytes for all seven console pages, the four signed-link pages in GET/POST states, and attachment preview pages. Diff is byte-exact after volatile masking. |
| Request replay | `belphegor-parity replay` sends each golden to either backend, applies the same mask, and writes a diff report. Exit non-zero on any diff not in the accepted-diff list. |
| SQLite compatibility | Open the same DB copy with both: Python reads a snapshot, Rust writes a scripted sequence, Python reopens and compares rows/snapshots; then reverse. Includes WAL sidecar files and `0600` modes. |
| SSE replay | Recorded event sequences are pushed into a fake store; assert exact frame bytes, `snapshot` first, `done` termination, and `: ping` at a shortened interval. A live fake child covers subscriber overflow (drop oldest). |
| HMAC cross-check | Python signs `/report`, `/access`, `/proceed`, `/setup` and a receipt; Rust verifies. Rust signs the same inputs; Python verifies. Any mismatch fails the harness. |
| Kill semantics | A fake slow child ignores SIGTERM and spawns a grandchild; assert SIGTERM to the group, escalation after 5 s, grandchild death, cancel consumed at both points, steer delivered exactly once. |
| Shadow diff (Phase 1+) | Same request to both backends; record status/headers/masked body; never serve the Rust answer until the phase gate. |
| Done rule | A phase is done only when the full Python suite passes and the harness is green; a harness change requires the same review as a contract change. |

## Test and verification strategy

Now (Python oracle):

```bash
python3 -m unittest discover -s tests -q
bash -n install.sh run.sh
cd frontend && npm ci && npm test && npm run build
```

Later (Rust):

```bash
cargo fmt --check
cargo clippy -- -D warnings
cargo test
cargo insta test
cargo run --bin belphegor-parity -- replay --backend python
cargo run --bin belphegor-parity -- replay --backend rust
```

Oracle rule: until Phase 5 completes, the Python suite and the Python server are
the reference. A Rust behavior that disagrees with Python is a Rust bug unless a
card and a version bump say otherwise. The frontend build stays committed; no
Node.js at runtime.

## Risks and mitigations

| Risk | Likelihood | Impact | Mitigation | Early warning |
| --- | --- | --- | --- | --- |
| Process-group kill/cancel timing drift | Medium | High | rustix `killpg`, same 5 s grace, fake-child tests, two cancel consumption points | stuck children after stop; duplicate runs |
| SSE backpressure or frame drift | Medium | Medium | fixed 256 queue, drop-oldest, byte-level frame tests, 15 s ping | growing memory; clients stuck on stale text |
| SQLite write concurrency/locking | Medium | High | per-worker connections, `busy_timeout=5000`, `BEGIN IMMEDIATE`, no async driver | `SQLITE_BUSY`; lost writes |
| Signed-link/HMAC drift | Low | High | message-string fixtures, cross-verification both directions, constant-time compare | 403 on old links; receipt rejected |
| Prompt/CLI text drift | Medium | High | prompt units and CLI invocation are frozen contracts with goldens | agents stop finding the board CLI |
| JSON key/ordering differences | High | Medium | struct field order matches Python dicts; byte goldens; compact SSE | snapshot diffs in tests/clients |
| Attachment streaming and CSP | Medium | Medium | MIME matrix tests, header assertions, sandbox CSP fixture | inline HTML runs with origin access; downloads break |
| Console HTML parity | Medium | Low | page-by-page byte snapshots after masking | layout/version pill diffs |
| Dual-runtime drift during migration | High | High | shadow diff log, one release cycle, flag rollback | diff count grows instead of shrinking |
| Toolchain/build reproducibility | Medium | Medium | bundled SQLite, pinned `Cargo.lock`, committed MSRV, `--locked` builds | clean-machine build fails |
| Scope creep | High | Medium | non-goals below; framework choice closed; contract changes need a card | PRs touching schema/features |
| Live-board data loss during delete purge | Low | High | parity delete test on DB copies; journal/report purge verified | missing rows/files after delete |
| Frontend assumptions about Python quirks | Medium | Medium | golden HTML/JSON from the real server, not hand-written | React panel blank/misparsed |

## Non-goals

- Rewriting the React/Vite frontend or its bundle.
- Redesigning the schema, renaming tables/columns, or changing ID formats.
- New features, new routes, new config keys, new labels, or new board semantics.
- Rewriting prompt text or changing the agent CLI contract/subcommands.
- Changing board rules: 7 columns, never auto-Done, audit policy, DONE gate,
  branch lifecycle, interrupt semantics.
- Deployment automation changes before Phase 5 (`install.sh`, systemd, `run.sh`).
- A database migration tool; the same SQLite file must open in both.

## Acceptance criteria

Phase 0 reviewer checklist:

- [ ] `docs/backend-migration/contract-inventory.md` exists and cites
  `path:line` for every current-behavior claim.
- [ ] This spec exists, matches the approved stack, and contains no Rust claim
  presented as implemented.
- [ ] Golden corpus covers 39 API handlers, 7 console pages, 4 signed-link
  pages, the SSE frame set, 5 journal event types, 11 tables, and 4 HMAC formats.
- [ ] Harness self-check passes against Python; a deliberately corrupted golden
  fails it (negative test).
- [ ] Rust skeleton builds offline with `--locked`; `cargo test` green.
- [ ] Python suite still 1,737 tests green; `bash -n` clean.
- [ ] `git status --porcelain` shows only `docs/` for this run; the skeleton
  card adds `parity/` and `rust/`, nothing else.
- [ ] `BELPHEGOR_BACKEND` is not read anywhere in the production Python path.

Overall migration checklist:

- [ ] Every phase gate met with harness evidence attached to its card.
- [ ] Python still default until Phase 5; rollback tag per phase.
- [ ] Cross-signed links and receipts verified in both directions.
- [ ] Same SQLite file read/written by both without conversion.
- [ ] Kill/interrupt parity proven with a fake stubborn child.
- [ ] Clean-machine install on Rust only; no Python serving dependency.
- [ ] `AGENTS.md`, README, install, and systemd updated in the same release.

## Ownership / workstreams

| Workstream | Owned Rust modules | Depends on | Reviewer focus |
| --- | --- | --- | --- |
| W1 HTTP/API | `src/http/`, `src/error.rs` | W2 contracts, W5 state | route table, status codes, JSON order, SSE |
| W2 Board/persistence | `src/board/` | — | schema, pragmas, ids, attachments, delete purge |
| W3 Runner/providers | `src/runner/`, `src/providers/`, `src/process/` | W2, W5 | kill timing, steer/cancel, stream parsers |
| W4 Journal/activity/reports | `src/journal/`, `src/activity/`, `src/reports/` | W2, W3 | event fields, transcript shapes, HMAC |
| W5 Config/build/console | `src/config/`, `src/build/`, `src/console/`, `src/webui/` | — | defaults, restart keys, version, HTML shell |
| W6 Harness/CI | `parity/`, `rust/tests/` | W1-W5 fixtures | masking, negative tests, diff triage |

Shared files reserved for the integrator (not edited by workstreams):
`Cargo.toml`, `Cargo.lock`, `rust/src/main.rs`, `rust/src/state.rs`,
`rust/src/http/mod.rs`, `rust/src/error.rs`, `parity/manifest.toml`, this
`docs/backend-migration/` directory, `install.sh`, `belphegor.service`,
`run.sh`, `README.md`, `AGENTS.md`.

## Open questions

None blocking Phase 0.

## Appendix: evidence

Commands run in this worktree on 2026-12-13 (branch `wip-7ceb439a`, short sha
`468776b`):

| Command | Result |
| --- | --- |
| `python3 -m unittest discover -s tests -q` | `Ran 1737 tests in 4.383s` — `OK` |
| `bash -n install.sh && bash -n run.sh` | exit 0 |
| `find . -name '*.py' -not -path './tests/*' -not -path '*/__pycache__/*' \| xargs wc -l` | 74 files, 28,081 lines |
| `find tests -name '*.py' \| wc -l`; `xargs wc -l` | 104 files, 32,413 lines |
| route scan of `belphegor/web/server.py` | 35 distinct `/api/*` paths, 39 method+path handlers, plus one catch-all webhook POST |
| schema scan of `providers/sqlite.py` | 11 `CREATE TABLE`, 12 `CREATE INDEX` (2 unique) |
| journal scan | 5 event types: `run.started`, `run.interrupt`, `branch.renamed`, `report_warning`, `run.finished` |
| prompt scan of `prompts.py` | 24 prompt units |
| settings scan | 45 settings; 26 restart-required |
| `cat VERSION` | `1.0.0` |

Not run in this pass (docs-only): `cd frontend && npm ci && npm test &&
npm run build`; no Rust toolchain command, because no Rust code exists.
