# Contract inventory — Belphegor backend (Python)

Reference for the Python -> Rust port. Every statement below was read from this
worktree (branch `wip-7ceb439a`) on 2026-12-13; line numbers are 1-based and
paths are relative to the repo root. Nothing here describes Rust code: no Rust
code exists yet.

Path abbreviations used in citations:

| Short | Full path |
| --- | --- |
| `server.py` | `belphegor/web/server.py` |
| `main.py` | `belphegor/main.py` |
| `runtime.py` | `belphegor/runtime.py` |
| `kanban.py` | `belphegor/kanban.py` |
| `sqlite.py` | `providers/sqlite.py` |
| `run_events.py` | `belphegor/run_events.py` |
| `activity.py` | `belphegor/activity.py` |
| `approvals.py` | `belphegor/approvals.py` |
| `reports.py` | `belphegor/reports.py` |
| `pr_links.py` | `belphegor/pr_links.py` |
| `verification.py` | `belphegor/verification.py` |
| `opencode.py` | `providers/opencode.py` |
| `claude.py` | `providers/claude.py` |
| `streaming.py` | `providers/streaming.py` |
| `common.py` | `providers/common.py` |
| `opencode_live.py` | `providers/opencode_live.py` |
| `runner.py` | `belphegor/runner.py` |
| `intake.py` | `belphegor/intake.py` |
| `overview.py` | `belphegor/overview.py` |
| `routing.py` | `belphegor/routing.py` |
| `prompt_build.py` | `belphegor/prompt_build.py` |
| `live_transcript.py` | `belphegor/live_transcript.py` |
| `attachment_preview.py` | `belphegor/web/attachment_preview.py` |
| `settings_schema.py` | `settings_schema.py` |

Baseline measured here: 74 non-test Python files / 28,081 lines; 104 test files
/ 32,413 lines / 1,737 tests; `python3 -m unittest discover -s tests -q` passes
in ~4.4 s.

---

## 1. HTTP surface

### 1.1 Server

| Fact | Value | Evidence |
| --- | --- | --- |
| Server class | `ThreadingHTTPServer` subclass `DisconnectQuietHTTPServer` | `server.py:174-197` |
| Handler | Single `Handler(BaseHTTPRequestHandler)` with `do_GET`/`do_POST`; `PUT`/`PATCH`/`DELETE`/`HEAD`/`OPTIONS` return bare 404 | `server.py:200`, `server.py:453-466` |
| Bind/port | `runtime.BIND` / `runtime.PORT`, defaults `127.0.0.1` / `8787` | `runtime.py:38-39`, `main.py:116` |
| Threads | One thread per request; SSE handler holds its thread until the client leaves | `server.py:286-331` |
| Startup | `serve_forever` in a daemon thread; reconcile loop in another | `main.py:117-118` |
| Graceful shutdown | SIGINT/SIGTERM once lets jobs finish; twice forces stop; source change exits 3 for reload | `main.py:128-185` |

### 1.2 Non-API routes

| Method | Path | Purpose | Response / notes | Evidence |
| --- | --- | --- | --- | --- |
| GET | `/`, `/ui` | App entry point | 302 `Location: /kanban`, `Content-Length: 0` | `server.py:427-439` |
| GET, POST | `/board`, `/board/*` | Legacy board URLs | 302 `/kanban` (POST included) | `server.py:441-447`, `server.py:806-807` |
| GET | `/static/*` | Console assets from `console/static` | Traversal-safe; `Cache-Control: no-cache` | `server.py:475-477`, `console/assets.py:44-73` |
| GET | `/favicon.ico`, `/favicon.svg`, `/apple-touch-icon.png`, `/site.webmanifest` | Root icon probes | Aliased to `/static/<name>` | `server.py:73-79`, `server.py:478-480` |
| GET | `/kanban` | Native board page | Full HTML shell, status 200 | `server.py:493-494`, `console/__init__.py:20-39` |
| GET | `/boards`, `/tools`, `/tasks`, `/settings`, `/prompts`, `/logs` | Console pages | Full HTML shell, status 200 | `server.py:481-492`, `console/layout.py:7-14` |
| GET, POST | `/access?t&c&a&i&s` | Access approve/deny page | 200 page/form; 400 malformed; 403 bad signature; 409 already answered | `server.py:215-223`, `approvals.py:414-455` |
| GET, POST | `/proceed?t&c&s` | Plan approval page | 200; 400 malformed; 403 bad signature; 409 already answered | `server.py:225-231`, `approvals.py:476-501` |
| GET, POST | `/setup?t&s` | Intake repo/mode selection form | 200; 403 bad signature; 409 session already active; 400 invalid selection | `server.py:233-242`, `intake.py:167-245` |
| GET, POST | `/report?t&c&s` | Standalone report / Q&A page | 200; 400 malformed; 403 bad signature; 404 missing report; 409 closed | `server.py:244-253`, `reports.py:409-449` |
| GET | `/health` | Liveness | `{ok, board, agent, version}` | `server.py:503-507` |

Console pages render from a registry of seven modules; each exposes `TITLE`,
`NAV`, `BODY`, `SCRIPTS` and is wrapped by one shared shell (`console/__init__.py:20-39`,
`console/layout.py:30-73`).

### 1.3 `/api/*` routes (39 method+path handlers, 35 distinct paths)

"Request" is the parsed query/JSON body; "Response" lists the top-level JSON keys.
Success is 200 unless stated. Native-board writes share one error mapper:
`KeyError`/`FileNotFoundError` -> 404, `ValueError` -> 400, else 500, body
`{"error": "..."}` (`server.py:264-271`). JSON responses always carry
`Cache-Control: no-store` (`server.py:255-262`).

| # | Method | Path | Purpose | Request | Response / status | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | GET | `/api/status` | Bridge status | — | `ok, board, agent, version, trigger_label, max_concurrent, run_timeout, shutting_down, uptime_sec, active_jobs, repos, board_url, config_path, env_path, pricing` | `server.py:508-529` |
| 2 | GET | `/api/boards` | Board/repo dashboard | `?force=1` | `boards, unlinked_repos, repos_root, tasks_root, standard_columns, error` | `server.py:530-533`, `overview.py:28-94` |
| 3 | POST | `/api/boards` | Create board/workspace | `{name, git_url?, mode: "worktree"\|"scratch"}` | `{ok, board, path, mode}`; 400 invalid; 500 failure | `server.py:903-917`, `overview.py:122-160` |
| 4 | GET | `/api/tasks` | Task-dir sizes | `?force=1` | `root, exists, total_bytes, count, dirs[]` | `server.py:534-537`, `ui_backend/tasks.py:40-70` |
| 5 | GET | `/api/tools` | Access tools state | — | `[{kind, description, state, variants}]` | `server.py:538-539`, `tools/__init__.py:64-84` |
| 6 | GET | `/api/settings` | Editable settings | — | flat `{ENV_KEY: value}` (allowlisted, non-secret) | `server.py:540-541`, `ui_backend/settings.py:36-42` |
| 7 | POST | `/api/settings` | Update config | `{settings: {KEY: value}, restart?: bool}` | `{ok, updated, restarting, restart_required, restart_keys}`; 400 | `server.py:816-847` |
| 8 | GET | `/api/settings/meta` | Settings schema view | — | `env_path, config_path, values, secrets, restart_keys` | `server.py:542-543`, `ui_backend/settings.py:76-84` |
| 9 | GET | `/api/models` | Pricing/model catalog | `?q&limit` (limit 1-2000) | `models, opencode_models, catalogs` | `server.py:544-558` |
| 10 | GET | `/api/prompts` | Prompt store | — | `path, units, cards` | `server.py:559-567` |
| 11 | POST | `/api/prompts` | Save unit override | `{id, text}` | `{ok, unit}`; 400 | `server.py:848-864` |
| 12 | GET | `/api/prompts/preview` | Preview assembled prompts | `?card_id` optional | preview dict; 400 on failure | `server.py:568-575`, `belphegor/prompt_build.py:215-245` |
| 13 | POST | `/api/prompts/reset` | Reset override(s) | `{id}` or `{all: true}` | `{ok, path, units, cards}`; 400 | `server.py:865-887` |
| 14 | POST | `/api/prompts/card` | Save per-card extra | `{card_id, text}` | `{ok, cards}`; 400 | `server.py:888-902` |
| 15 | GET | `/api/logs` | Session log list/tail | `?id`, `?tail` (default 200, capped 1-1000) | `{recent_logs}` or `{session_id, total_lines, lines}`; 404/400 | `server.py:576-590`, `ui_backend/logs.py:12-61` |
| 16 | POST | `/api/service` | Restart/stop request | `{action}` | `{ok, message}`; 400 | `server.py:918-926` |
| 17 | POST | `/api/tasks/delete` | Delete task dir(s) | `{name}` or `{all: true}` | `{ok, ..., tasks_overview}`; 409 while active, 404, 400 | `server.py:927-965` |
| 18 | GET | `/api/kanban/boards` | Board list | — | `{boards: [...]}` | `server.py:591-597`, `kanban.py:77-93` |
| 19 | GET | `/api/kanban/board` | Board snapshot | `?board_id` (required) | `id, name, columns, labels, cards, trigger_label, build_id`; 400 | `server.py:598-612`, `kanban.py:170-189` |
| 20 | GET | `/api/kanban/card` | Card detail | `?card_id` (required) | `{card, runs, workspace}`; 400/404 | `server.py:613-623`, `kanban.py:462-489` |
| 21 | GET | `/api/kanban/activity` | Run history + agent tree | `?card_id` (required) | `{card_id, runs, nodes, available}`; 400/404 | `server.py:624-644`, `activity.py:829-880` |
| 22 | GET | `/api/kanban/transcript/stream` | Live transcript SSE | `?card_id&node_id&after&limit` (limit 1-500, default 200) | SSE (see 1.4); 400 | `server.py:286-331`, `server.py:645-646` |
| 23 | GET | `/api/kanban/transcript` | Transcript page | `?card_id&node_id&after&limit&tail&updated_after` (limit 1-500, default 2000) | `node_id, entries, next_cursor, next_updated_at, done, available, live`; 400 | `server.py:647-702`, `activity.py:1373-1426` |
| 24 | GET | `/api/kanban/attachment` | Attachment bytes/page | `?id` (required), `?download=1`, legacy `?inline=1` | bytes or HTML preview; 400/404/501 | `server.py:703-775` |
| 25 | GET | `/api/kanban/report` | Saved report | `?card_id`, `?comment_id` | `{report, url}` or `{report: summary}`; 404/400 | `server.py:776-799` |
| 26 | POST | `/api/kanban/report` | Report Q&A action | `{card_id, comment_id, action, answers?, reply_text?}` | `{ok, flash}`; 404/400/409/403 | `server.py:966-995` |
| 27 | POST | `/api/kanban/access` | Approve/deny access | `{card_id, comment_id, action, items?}` | `{ok, flash}` or `{error}`; 400/409/403 | `server.py:996-1024` |
| 28 | POST | `/api/kanban/attachments` | Upload attachment | raw body + `?card_id&name`; `Content-Type` header | `{ok, attachment}`; 400/413 | `server.py:1025-1063` |
| 29 | POST | `/api/kanban/pr-sync` | Force PR link sync | `{card_id}` or `{task_id}` | `{ok, card_id, links, pr_sync:{last_checked_at,last_error}}`; 400/404/500 | `server.py:1064-1109` |
| 30 | POST | `/api/kanban/cards` | Create card | `{board_id, list_id, title, description?, labels?, blocker_ids?}` | `{ok, card}`; 400, 404 unknown blocker, 409 cross-board blocker | `server.py:1133-1148` |
| 31 | POST | `/api/kanban/edit` | Edit title/description | `{card_id, title?/description?}` | `{ok, ...}`; 400/404 | `server.py:1149-1168` |
| 32 | POST | `/api/kanban/delete` | Delete card + purge | `{card_id}` | `{ok, ...}`; 409 busy, 404 missing, 400 | `server.py:1169-1180` |
| 33 | POST | `/api/kanban/labels` | Add/remove/edit/delete label | `{action: add\|remove\|edit\|delete, card_id?, title?, color?, label_id?}` | `{ok, ...}`; 400 | `server.py:1181-1216` |
| 34 | POST | `/api/kanban/move` | Move card | `{card_id, list_id, position?}` | `{ok, ...}`; 400 | `server.py:1217-1242` |
| 35 | POST | `/api/kanban/links` | Add/remove blocker link | `{card_id, blocker_id, action: add\|remove}` | `{ok, card}`; 400, 404 unknown, 409 cycle/self/cross-board | `server.py:1254-1283` |
| 36 | POST | `/api/kanban/audit` | Request audit | `{card_id}` | `{ok, card_id, queued}`; 400 | `server.py:1243-1247`, `kanban.py:901-928` |
| 37 | POST | `/api/kanban/comments` | Post user comment | `{card_id, text}` | `{ok, ...}`; 400 | `server.py:1248-1253`, `kanban.py:930-938` |
| 38 | POST | `/api/kanban/interrupt` | Interrupt/steer or stop | `{card_id, text?}` | `{ok, card_id, delivery, comment_id}`; 409 `NoLiveRun`; 400 | `server.py:1284-1311`, `kanban.py:1058-1140` |
| 39 | POST | `/api/kanban/stop` | Legacy stop (text ignored) | `{card_id, text?}` | same as 38 with `delivery: "stopped"`; 409 | `server.py:1294-1296`, `kanban.py:1017-1055` |
| — | POST | any other path | Platform webhook fallback | provider-verified body | 401 bad signature, 400 parse failure, 503 shutting down, 200 otherwise | `server.py:1314-1345` |

Writes 30–39 return `{ok: true}` merged with the service result: cards get
`card`, other dict results are merged, scalars become `result`
(`server.py:1304-1311`). Routes 26–29 return their own explicit shapes.

### 1.4 SSE

| Fact | Value | Evidence |
| --- | --- | --- |
| Endpoint | Only `/api/kanban/transcript/stream` | `server.py:645` |
| Headers | `200`, `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `Connection: close`, `X-Accel-Buffering: no`, no `Content-Length` | `server.py:273-284` |
| Frame format | `event: <name>\ndata: <compact JSON>\n\n`; JSON uses `separators=(",",":")` and `default=str` | `server.py:118-121` |
| Events | `snapshot` (first, always), `entry` (`{entry}`), `done` (`{done: true}`) | `server.py:124-166` |
| Keep-alive | `: ping\n\n` every 15 s while idle (`SSE_PING_SECONDS`) | `server.py:71`, `server.py:152` |
| No store / error | `snapshot` then immediate `done`, client falls back to polling | `server.py:136-146` |
| Live entry shape | `seq, key, ts, role, kind, text, summary, tool, status, done, live=true` | `belphegor/live_transcript.py:49-76` |
| Backpressure | Subscriber queue bounded at 256 (`SUBSCRIBER_QUEUE_MAX`); oldest frame dropped on overflow; never blocks the provider | `belphegor/live_transcript.py:37`, `236-261` |
| Disconnect | `BrokenPipeError`/`ConnectionResetError`/`OSError`/`ValueError` logged at debug, handler returns | `server.py:319-331` |

### 1.5 Attachments

| Input MIME | No flag | `download=1` | Evidence |
| --- | --- | --- | --- |
| `image/png,jpeg,gif,webp,avif` | inline, real type | attachment download | `server.py:46-53`, `752-755` |
| `application/pdf`, `text/plain` | inline, real type | attachment download | `server.py:53`, `752-755` |
| `text/html`, `application/xhtml+xml`, `image/svg+xml` | inline, real type + `Content-Security-Policy: sandbox allow-scripts allow-popups` | downgraded to `application/octet-stream` | `server.py:58-68`, `355-367` |
| Text-ish (`application/json/xml/js/yaml`, `text/csv/markdown`, other `text/*`) | generated preview page, text capped at 200,000 chars, download button | raw download | `server.py:760-775`, `belphegor/web/attachment_preview.py:26-69` |
| Other binaries | generated filename/MIME/size page with Download | raw download | `server.py:760-775`, `attachment_preview.py:119+` |

Always sent for downloads: `X-Content-Type-Options: nosniff` and an ASCII+RFC 5987
`Content-Disposition` (`server.py:85-115`, `333-380`). Upload size limit is
`runtime.MAX_ATTACHMENT_BYTES` (default 100 MiB) and returns 413
(`server.py:1037-1046`, `runtime.py:287`).

---

## 2. Persistence

### 2.1 SQLite board

Default DB `~/.local/share/belphegor/board/board.sqlite3`, attachments
`.../board/attachments` (`sqlite.py:400-420`). Overrides: `[paths] board_db` /
`board_attachments` or `BELPHEGOR_BOARD_DB` / `BELPHEGOR_BOARD_ATTACHMENTS`.
11 tables, 12 indexes (`sqlite.py:228-346`).

| Table | Key columns | Indexes / constraints |
| --- | --- | --- |
| `boards` | `id PK`, `name`, `position REAL`, `created_at`, `updated_at` | — |
| `lists` | `id PK`, `board_id FK CASCADE`, `name`, `type CHECK(active,closed,archive,trash)`, `position REAL`, timestamps | `idx_lists_board(board_id, position, id)` |
| `cards` | `id PK`, `board_id FK`, `list_id FK`, `title`, `description`, `position REAL`, timestamps | `idx_cards_list(list_id, position, id)`, `idx_cards_board(board_id, position, id)` |
| `labels` | `id PK`, `board_id FK`, `title`, `color`, `position REAL`, timestamps | unique `idx_labels_board_title(board_id, lower(title))`; `idx_labels_board` |
| `card_labels` | `card_id FK`, `label_id FK`, `created_at`; PK `(card_id, label_id)` | `idx_card_labels_label(label_id)` |
| `comments` | `seq INTEGER PK AUTOINCREMENT`, `id UNIQUE`, `card_id FK`, `body_text`, `body_raw`, `author_kind CHECK(bot,human)`, `author_username`, timestamps | `idx_comments_card(card_id, created_at, seq)` |
| `checklists` | `id PK`, `card_id FK`, `name`, `position REAL`, timestamps | unique `idx_checklists_card_name(card_id, lower(name))`; `idx_checklists_card` |
| `checklist_items` | `id PK`, `checklist_id FK`, `text`, `done CHECK(0,1)`, `position REAL`, timestamps | `idx_checklist_items_list(checklist_id, position, id)` |
| `attachments` | `id PK`, `card_id FK`, `name`, `kind CHECK(file,link)`, `url`, `mime_type`, `size_bytes`, `storage_path`, `created_at` | `idx_attachments_card(card_id, created_at, id)` |
| `card_links` | `blocker_id FK`, `blocked_id FK`, `created_at`; PK `(blocker_id, blocked_id)` | `idx_card_links_blocked(blocked_id)` |
| `board_meta` | `key PK`, `value`; rows `schema_version=1`, `created_at` | — |

Connection and write discipline:

| Fact | Value | Evidence |
| --- | --- | --- |
| Connections | One per thread (`threading.local`) | `sqlite.py:433-458` |
| PRAGMAs | `busy_timeout=5000`, `foreign_keys=ON`, `journal_mode=WAL`; connect timeout 5.0 s, `isolation_level=None` | `sqlite.py:429-442` |
| Writes | explicit `BEGIN IMMEDIATE` ... `COMMIT`, rollback on exception | `sqlite.py:472-482` |
| Positions | `REAL`, seeded in 65536 steps | `sqlite.py:801` |
| File modes | DB, `-wal`, `-shm` chmod `0600`; dirs `0700` | `sqlite.py:452-465` |
| IDs | 19-digit numeric strings from `time.time_ns()`, monotonic within the process | `sqlite.py:98-114` |
| Timestamps | ISO-8601 UTC, second resolution, `Z` suffix | `sqlite.py:117-118` |
| Attachments on disk | `<attachments>/<id[:2]>/<id>`, atomic replace, `0600`; DB stores the absolute `storage_path` | `sqlite.py:1701-1730` |
| Seed | 7 columns and labels; trigger label color `4f7cff`, `just-do-it` `ad1457`; retired label purge | `sqlite.py:40-77`, `732-777` |
| Imported MIME | explicit stored type, then suffix, then magic-byte sniff, then name | `sqlite.py:173-198` |

Columns seeded in order: `Backlog`, `To-Do`, `Queue`, `Need Action`,
`Planning`, `Doing`, `Done` (`sqlite.py:46-56`). Session IDs are stored as a
trailing description footer and re-exposed as a `session:<id>` label
(`sqlite.py:86-96`, `566-574`).

### 2.2 Run journal

| Item | Value | Evidence |
| --- | --- | --- |
| Root | `<state_root>/runs/<task_id>/<session_id>/` (`state_root` default `~/.local/share/belphegor`) | `run_events.py:103-118`, `runtime.py:42` |
| Files | `events.jsonl` (append-only, source of truth), `meta.json` (convenience, last 50 runs) | `run_events.py:6-9`, `31`, `265-316` |
| run_id | `<safe_task>/<safe_session>/<UTC stamp>-<8 hex>` | `run_events.py:337-338` |
| Modes | files `0600`, directories `0700` | `run_events.py:176-193` |
| Event envelope | `seq` (int), `ts` (epoch float), `run_id`, `type`, plus per-type fields | `run_events.py:403-412` |
| Serialization | `json.dumps(..., ensure_ascii=False, default=str)`, one line + `\n`, flushed | `run_events.py:412-415` |
| Sequence | `_next_seq` derived from the file under a process-wide RLock | `run_events.py:194-235`, `397` |

Event types (5 in total, emitted by the runner/journal):

| Type | Fields | Evidence |
| --- | --- | --- |
| `run.started` | `task_id, session_id, agent, model, cwd, label, kind, trigger, comment_id` | `run_events.py:342-371` |
| `run.interrupt` | `reason: "steer"\|"stop"` | `runner.py:719` |
| `branch.renamed` | `old`, `new`, `repos` | `runner.py:1053-1057` |
| `report_warning` | warning payload | `runner.py:1184-1187` |
| `run.finished` | `status, model, git_footer, summary, ended_at` | `run_events.py:422-452` |

`meta.json` mirrors run entries with `status`, `started_at/started_ts`,
`ended_at/ended_ts`, `summary` (`run_events.py:265-316`).

### 2.3 Reports and Q&A

| Item | Value | Evidence |
| --- | --- | --- |
| Directory | `<state_root>/reports` | `runtime.py:44` |
| Files | `<task_id>_<comment_id>.json` and `<task_id>_latest.json`, `indent=2` | `report/store.py:38-52` |
| Detail keys | `task_id, comment_id, title, status, mode, phase, agent_name, model, git_footer, saved_at, body_html, attachments, questions, pr_links, pr_sync, followups, still_open, access` | `reports.py:290-308` |
| Summary keys | `comment_id, title, status, saved_at` | `reports.py:203-214` |
| Actions | `submit`, `proceed`, `proceed_defaults`, `free_reply`, `mark_done`, `audit` | `reports.py:38-40` |
| Missing specific report | 404; never falls back to `_latest.json` | `report/store.py:54-74` |

### 2.4 Signed links (all HMAC-SHA256, hex truncated to 32 chars, secret `WEBHOOK_SECRET`)

| Link | Query keys | Signed message | Evidence |
| --- | --- | --- | --- |
| Report | `t`, `c`, `s` | `report\|<task>\|<comment>` | `report/store.py:14-36` |
| Access | `t`, `c`, `a`, `i`, `s` | `<task>\|<comment>\|<action>\|<items joined by ",">` | `approvals.py:231-246` |
| Proceed | `t`, `c`, `s` | `<task>\|<comment>\|proceed` | `approvals.py:461-472` |
| Setup | `t`, `s` | `setup\|<task>` | `intake.py:31-37` |

Comparison uses `hmac.compare_digest`; base URL is `BELPHEGOR_APPROVAL_BASE`,
falling back to `BELPHEGOR_PUBLIC_URL` (`approvals.py:226-228`).

### 2.5 Verification receipt

| Fact | Value | Evidence |
| --- | --- | --- |
| Path | `<state_root>/verification/<safe task_id>.json`, name sanitized and capped at 128 chars | `verification.py:372-379`, `runtime.py:46` |
| Payload | `{tree, checks: [[command, result], ...], at, clean}`; max 12 checks, 200 chars each | `verification.py:52-53`, `382-387` |
| Signed envelope | `{"payload": <payload>, "sig": <hex>}` | `verification.py:399-417` |
| Canonical bytes | `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)` UTF-8 | `verification.py:390-397` |
| Tree hash | SHA-256 over committed tree sha + `status --porcelain=v1 -z` + binary diff + untracked digest, truncated to 12 hex | `verification.py:7-29`, `235-270` |
| Write | temp file + fsync + `chmod 0600` + `os.replace` | `verification.py:404-434` |

### 2.6 Version and build identity

| Fact | Value | Evidence |
| --- | --- | --- |
| Base | Root `VERSION` file (`1.0.0` here), validated as permissive semver | `version.py:22-63` |
| Runtime version | `<base>+build.<commit-count>.<short7>[.dirty]` | `version.py:65-80` |
| Disable metadata | `BELPHEGOR_VERSION_BUILD=off\|0\|false\|no` (process env only) | `version.py:113-126` |
| Git calls | `git rev-list --count HEAD`, `rev-parse --short=7 HEAD`, `status --porcelain --untracked-files=no`; 2 s timeout, `GIT_OPTIONAL_LOCKS=0` | `version.py:82-111` |
| Board `build_id` | First 12 hex of SHA-256 over `console/static/kanban` bundle inputs | `belphegor/build_info.py:23-72` |

### 2.7 Other persisted state

| Item | Path | Evidence |
| --- | --- | --- |
| Prompt overrides | `<state_root>/prompt-overrides.json`, JSON `{version, overrides, cards}`, 512 KiB cap, atomic `0600` | `prompts.py:35-36`, `527-545`, `567-610` |
| Session logs | `<state_root>/logs/<session>.jsonl` | `runtime.py:43`, `ui_backend/logs.py:12-61` |
| Task dirs | `<tasks_root>/<board>-task-<card>-<wip>` (`tasks_root` default `~/workspace/kanban-tasks`) | `runtime.py:41`, `kanban.py:348-358` |
| Config | `~/.config/belphegor/config.toml` (0600, dir 0700); legacy env file read-only fallback | `config.py:1-13`, `77-110` |
| PR link sidecar | `<state_root>/reports/<task_id>.prs.json`, JSON `{version: 1, task_id, links[], last_checked_at, last_error, updated_at}` (`indent=2`, `sort_keys=True`, atomic `0600`); a legacy bare `links` list is still accepted | `pr_links.py:217-218`, `265-295`, `221-244` |

Write behavior differs per store and a port must keep it:

| Store | Behavior | Evidence |
| --- | --- | --- |
| Board SQLite | `BEGIN IMMEDIATE` + `COMMIT`; WAL; `0600` re-applied after commit | `sqlite.py:472-482` |
| Run journal | append + `flush`, no `fsync`; one line per event | `run_events.py:412-415` |
| Reports | plain `Path.write_text`, no temp file or replace | `report/store.py:38-52` |
| PR link sidecar | temp file + `fsync` + `os.replace`, `0600` | `pr_links.py:265-295` |
| Prompt overrides | temp file + `fsync` + `os.replace`, `0600` | `prompts.py:567-610` |
| Verification receipt | temp file + `fsync` + `os.replace`, `0600` | `verification.py:404-434` |
| Config | temp file + `fsync` + `os.replace`, `0600`, parent `0700` | `config.py:365-388` |

---

## 3. Agent/runtime

### 3.1 Claude Code

| Fact | Value | Evidence |
| --- | --- | --- |
| Binary | `CLAUDE_BIN`, else `shutil.which("claude")`, else `~/.local/bin/claude` | `claude.py:283-293` |
| Headless command | `claude -p <prompt> --output-format stream-json --verbose --include-partial-messages --max-turns <N> --permission-mode bypassPermissions --append-system-prompt <sys> --agents <json>`; optional `--model`; `--resume <sid>` or `--session-id <sid>` | `claude.py:491-520` |
| Auditor command | `claude -p --output-format stream-json --verbose --allowedTools Read,Grep,Glob --append-system-prompt <auditor>`; optional `--model` | `claude.py:604-626` |
| Session ID | UUID; a `ses...` id is treated as belonging to OpenCode | `belphegor/task_model.py:28-46` |
| Stream parser | JSONL objects; assistant blocks `text`, `tool_use`, `tool_result`; `result` objects | `activity.py:1274-1305`, `claude.py:395-467` |
| Subagent transcripts | `~/.claude/projects/.../subagents/*.jsonl`, plus legacy state root | `activity.py:422-560` |

### 3.2 OpenCode

| Fact | Value | Evidence |
| --- | --- | --- |
| Binary | `BELPHEGOR_OPENCODE_BIN`, else `which opencode`, else `opencode` | `opencode.py:281-287` |
| Command (no live server) | `opencode run --standalone --format json [--session <sid>] [--model <m>] [--agent <a>] <prompt>` | `opencode.py:332-362` |
| Command (live server) | `opencode run --server <loopback url> --format json ...` | `opencode.py:351-352` |
| Live server | One private `opencode serve` per task, loopback port, Basic-auth user `opencode`, random password via `OPENCODE_PASSWORD` | `providers/opencode_live.py:1-26`, `374-435` |
| SSE source | `GET <url>/api/event?types=<comma list>` with Basic auth and `Accept: text/event-stream` | `opencode_live.py:42-57`, `570-576` |
| Event types | `session.reasoning.*`, `session.text.*`, `session.tool.input.*`, `session.tool.called/progress/success/failed`, `session.idle` | `opencode_live.py:42-57` |
| Fallback | If server start or SSE fails, run `--standalone`; persisted transcript remains authoritative | `opencode.py:653-683`, `opencode_live.py:11-13` |
| Session ID | Must start with `ses` | `belphegor/task_model.py:28-42` |
| Persisted transcript | OpenCode SQLite store read read-only; `session export` capped per task | `activity.py:1038-1050`, `opencode.py:59-63`, `944` |

Both providers get the same streaming harness: own session
(`start_new_session=True`), stdout pipe, stderr to an anonymous temp file,
wall-clock timeout that kills the process group (`streaming.py:78-113`).

### 3.3 Process supervision and kill timing

| Fact | Value | Evidence |
| --- | --- | --- |
| Registry | `ProcRegistry`: pid -> (proc, card_id, container); thread-safe | `common.py:82-136` |
| Timeout kill | `os.killpg(pid, SIGKILL)` (docker kill first when containerized) | `common.py:67-79` |
| Stop/interrupt kill | `SIGTERM` to each card's process group, poll every 50 ms up to 5.0 s grace, then `SIGKILL` to survivors | `common.py:138-205` |
| Scope | Only processes tagged with the target card id are touched | `common.py:138-205` |
| Migration note | A replacement must keep the process group id (not just the child pid) to kill grandchildren | `common.py:161-205` |

### 3.4 Cancel / steer semantics

| Fact | Value | Evidence |
| --- | --- | --- |
| Interrupt with text | post user comment -> queue steer text -> cancel -> kill card procs -> force exactly one follow-up run; delivery `interrupted` or `queued` | `kanban.py:1058-1140` |
| Stop | cancel + kill + drop queued follow-up + drop steer text; delivery `stopped` | `kanban.py:1017-1055` |
| Cancel flags | `runtime.cancel_card(cid, reason)` / `cancel_reason`; consumed at turn start and again before the provider call | `runtime.py:254-278`, `runner.py:681-740` |
| Steer inbox | `queue_steer` / `peek_steer` / `take_steer`; entries `{comment_id, text}`; drained only for the entries actually placed in the prompt | `runtime.py:200-252` |
| Steer prompt | `prompt_build.steer_block`: `- <line>` bullets under header/footer | `belphegor/prompt_build.py:43-58` |
| Stop note | `⏹ _Stopped by user — the card stays in Need Action. Comment to continue._` | `runner.py:728-736` |
| Interrupt reply | `⏹ Interrupted by user.` plus ` Continuing with your message.` for a steer (published by the cancelled turn) | `runner.py:354-358` |
| Audit rule | An audit cannot be interrupted; a message queues until it finishes | `kanban.py:1079-1084` |

### 3.5 Transcript nodes and subagents

| Fact | Value | Evidence |
| --- | --- | --- |
| Node kinds | `main` for root, `subagent` for children | `activity.py:347` |
| Subagent label | `[subagent] <role> · <description>`, truncated to 160 chars, prefix literal | `common.py:228-240` |
| Live seq base | `10**12`, so live rows sort after persisted rowids | `belphegor/live_transcript.py:32` |
| Session footer | `<!-- <provider>-session:<id> -->` at end of description; provider prefix `[A-Za-z][A-Za-z0-9_-]{0,31}` | `sqlite.py:86-93` |
| Editor footer preservation | `kanban.edit_card` / `POST /api/kanban/edit` keeps the marker; retired `scripts/belphegor.py edit` also kept it | `belphegor/kanban.py:563`, `scripts/belphegor.py:23-28` |

### 3.6 Board semantics (contract, documented in AGENTS.md)

| Fact | Value | Evidence |
| --- | --- | --- |
| Columns | 7, in order Backlog, To-Do, Queue, Need Action, Planning, Doing, Done | `AGENTS.md:16`, `sqlite.py:46-56` |
| Never auto-Done | Clean DONE and every audit land in Need Action | `AGENTS.md:18`, `belphegor/routing.py:1-27` |
| DONE gate | Unpushed commits or dirty tracked files keep a repo card in Need Action; plan-only exempt | `runner.py:1496-1551`, `AGENTS.md:20` |
| Branch lifecycle | placeholder `wip-<8hex>`, agent `BRANCH:` slug once, rename before publish, frozen after push/PR | `belphegor/task_model.py:147-155`, `AGENTS.md:64-81` |
| Audit flags | `audited`, `audit-request`, `audit:<flag>` for `dangerous,out-of-scope,secrets,incomplete` | `belphegor/audit.py:18-35` |
| Queue | cards wait in configured `queue` bucket while slots are busy | `runner.py:513`, `runtime.py:103-111` |

---

## 4. Configuration

Resolution: `config.toml` is authoritative; ambient env fills keys it does not
define; the legacy `~/.config/belphegor/env` is a read-only fallback. Path
overrides are `BELPHEGOR_CONFIG_FILE` / `BELPHEGOR_ENV_FILE` (`config.py:219-248`).
45 settings are declared; 30 are editable through the console, 13 are read-only
(no console editing), 2 are secret (status only). 26 keys are in
`RESTART_REQUIRED_KEYS` (everything except the 4 `restart=False` pricing keys,
the 2 secret keys, and the 13 read-only entries) (`settings_schema.py:303-315`,
`366-386`).

| Key (TOML) | Default | Validation | Restart |
| --- | --- | --- | --- |
| `runtime.agent_provider` | `opencode` | `opencode\|claude` | yes |
| `runtime.max_concurrent` | 2 | int 1-16 | yes |
| `runtime.run_timeout` | 3600 | int 30-86400 | yes |
| `runtime.require_intake` | 1 | bool | yes |
| `runtime.notify` | `auto` | `auto\|off` | yes |
| `runtime.max_attachment_mb` | 100 | int 1-1024 | yes |
| `runtime.reconcile_every` | 60 | int 5-3600 | yes |
| `runtime.ssl_cert_file` | `""` | path, advanced | yes |
| `runtime.port` | 8787 | int 1-65535, read-only | yes (file edit) |
| `runtime.bind` | `127.0.0.1` | text, read-only | yes (file edit) |
| `runtime.public_url` | `http://localhost:8787` | url, read-only | yes (file edit) |
| `models.opencode` | `["openrouter/anthropic/claude-haiku-5.5"]` | model list | yes |
| `models.opencode_agent` | `""` | text | yes |
| `models.opencode_bin` | `opencode` | path | yes |
| `models.worker` | `openrouter/mistralai/devstral-2512` | model | yes |
| `models.reviewer` | `""` | model | yes |
| `models.orchestrator` | `[]` | model list | yes |
| `models.auditor` | `[]` | model list | yes |
| `models.claude` | `[]` | model list | yes |
| `models.claude_bin` | `""` | path | yes |
| `models.opencode_config` | `""` | path | yes |
| `board.trigger_label` | `ai` | text, read-only | yes (file edit) |
| `board.bot_username` | `belphegor` | text, read-only | yes (file edit) |
| `board.backlog_bucket` | `backlog` | text, read-only | yes (file edit) |
| `board.queue_bucket` | `queue` | text, read-only | yes (file edit) |
| `board.planning_bucket` | `planning` | text, read-only | yes (file edit) |
| `board.just_do_it_label` | `just-do-it` | text, read-only | yes (file edit) |
| `board.default_board_name` | `General` | text, read-only | yes (file edit) |
| `paths.tasks_root` | `~/workspace/kanban-tasks` | path | yes |
| `paths.state_root` | `~/.local/share/belphegor` | path | yes |
| `paths.repos_root` | `~/workspace/belphegor/repos` | path | yes |
| `paths.extra_repos` | `[]` | `name=path` list | yes |
| `paths.share_cargo_target` | true | bool | yes |
| `paths.prompts_file` | `<state_root>/prompt-overrides.json` | path | yes |
| `paths.board_db` | `<state_root>/board/board.sqlite3` | path | yes |
| `paths.board_attachments` | `<state_root>/board/attachments` | path | yes |
| `pricing.catalog_timeout` | 10 | float 1-60 | no |
| `pricing.url` | `https://openrouter.ai/api/v1/models` | url | no |
| `pricing.cache_ttl` | 21600 | int 0-2592000 | no |
| `pricing.model_pricing` | `""` | JSON object | no |
| `secrets.webhook_secret` | `""` | secret | yes |
| `secrets.opencode_config_content` | `""` | JSON, secret | yes |
| `BELPHEGOR_CONFIG_FILE` | `~/.config/belphegor/config.toml` | derived, read-only | n/a |
| `BELPHEGOR_VERSION` | `""` (runtime value) | derived, read-only | n/a |
| `BELPHEGOR_ENV_FILE` | `~/.config/belphegor/env` | derived, read-only | n/a |

`[tools]` is not a settings group: every access tool is its own declarative
`[tools.<name>]` table (`description`, `env`, `check`, `opens_pr`, `one_run`),
the spec names are validated and invalid entries are skipped. Nothing is
available by default, and the retired `enabled` / `aws_readonly_profiles` /
`ap_bin` keys are ignored rather than honoured (`tools/__init__.py:1-19`,
`35-37`, `116-148`; `settings_schema.py:43-51`).

`POST /api/settings` recomputes which changed keys are in
`RESTART_REQUIRED_KEYS` and returns them; `restart: true` also requests a
service restart (`server.py:823-845`). Only the 26 editable restart keys appear
in that list: read-only/derived keys are changed by editing the file (then a
manual restart), and secret keys are excluded from the console list but still
require a restart in practice.

---

## 5. Agent-facing CLI (retired, historical)

`scripts/belphegor.py` was the former agent-facing CLI and is retired (`e90bd60`).
Agents now operate the board through the bridge's HTTP API (`/api/kanban/*`),
documented in `skills/belphegor/SKILL.md`. The historical CLI opened the SQLite
board directly (no bridge required) and enforced guardrails in code: it refused
`access:*`/`session:*` label edits and `approve`/`deny` comments, preserved the
session footer, and never attached the trigger label without `--trigger`
(`archive/python-oracle/tests/test_board_cli.py` retains its archived tests).

The table below is kept as historical reference only:

| Subcommand | Arguments | Evidence |
| --- | --- | --- |
| `health` | — | `scripts/belphegor.py:544` |
| `boards` | `--json` | `546-547` |
| `board` | `--json` | `549-550` |
| `show` | `card_id`, `--json` | `552-554` |
| `create` | `title`, `--desc`, `--list` (default `Backlog`), `--repo`, no-op legacy flags (`--workspace`, `--plan-first`, `--direct`, `--just-do-it`, `--orchestrator`), `--trigger` | `556-591` |
| `move` | `card_id`, `list` | `593-595` |
| `edit` | `card_id`, `--title`, `--desc` | `597-602` |
| `comment` | `card_id`, `text` | `604-606` |
| `label` | `card_id`, `add\|remove`, `label`, `--confirm-trigger` | `608-612` |
| `checklist` | `card_id`, `add-list\|add\|check\|uncheck\|delete-item\|delete-list`, `target`, `--list`, `--done` | `614-626` |
| `delete` | `card_id` | `628-638` |

Historical: `skills/belphegor/SKILL.md`, `AGENTS.md` and `README.md` no longer
reference `python3 scripts/belphegor.py ...`; they point at the HTTP API and
`skills/belphegor/SKILL.md`.

---

## 6. Port gotchas

1. **JSON key order is observable.** `json.dumps` preserves dict insertion order;
   goldens and clients may compare payload text. Rust structs must serialize
   fields in the same order (`server.py:255-262`, `118-121`).
2. **SSE frames are compact and stringify non-JSON values.** `separators=(",",":")`
   and `default=str`; pretty-printing breaks byte-level fixtures
   (`server.py:118-121`).
3. **Card/board/list/comment ids are strings, not integers.** 19 numeric digits
   from `time_ns`; parsing them as integers overflows some platforms and breaks
   lexicographic ordering (`sqlite.py:98-114`).
4. **Timestamps have three precisions.** Board rows: seconds + `Z`; live
   transcript: milliseconds + `Z`; journal: raw epoch float (`sqlite.py:117-118`,
   `live_transcript.py:40-46`, `run_events.py:403-408`).
5. **Two different body limits, and only some routes enforce the first.** The
   JSON helper caps at 1 MiB and maps overflow to 400, but `/api/settings`,
   `/api/boards`, `/api/service`, and `/api/tasks/delete` read the body without
   that cap; attachments cap at `MAX_ATTACHMENT_BYTES` and return 413
   (`server.py:410-425`, `816-817`, `903-904`, `918-919`, `927-928`, `1032-1046`).
6. **Cross-origin write checks are selective.** Only the native-board writes
   (report/access/attachments/pr-sync and the 10-card-action tuple) reject a
   foreign `Origin` with 403; `/api/settings`, `/api/prompts*`, `/api/boards`,
   `/api/service`, `/api/tasks/delete` do not (`server.py:382-408`, `967`,
   `997`, `1026`, `1065`, `1122`).
7. **Attachment behavior depends on MIME, not extension.** Active HTML/SVG is
   inline only with `sandbox` CSP; `download=1` downgrades it to
   `application/octet-stream` (`server.py:333-369`).
8. **`Content-Disposition` needs ASCII folding plus RFC 5987.** Non-latin-1
   filenames must not raise in the header writer (`server.py:85-115`).
9. **SSE is unbounded and closes the connection.** `HTTP/1.1`,
   `Connection: close`, no `Content-Length`, `X-Accel-Buffering: no`, 15 s
   `: ping` comments (`server.py:273-284`, `71`).
10. **Slow SSE clients lose frames, not the stream.** Queue max 256, oldest
    dropped, then a fresh snapshot resynchronises (`live_transcript.py:37`,
    `236-261`).
11. **Kill must target the process group.** `SIGTERM` to pgid, 5 s grace, then
    `SIGKILL`; killing only the direct child leaves agent grandchildren alive
    (`common.py:138-205`).
12. **Cancel is consumed twice.** At `run_task` entry and immediately before the
    provider call; a stop aimed at a not-yet-spawned turn must cost one aborted
    turn, not be ignored (`runner.py:681-740`).
13. **Session IDs are provider-scoped.** OpenCode ids start with `ses`, Claude
    ids are UUIDs; a mismatch means "start a new session", not "resume"
    (`belphegor/task_model.py:28-46`).
14. **The description footer is the session store.** Regex-parsed from the end
    of the description and re-exposed as a `session:<id>` label
    (`sqlite.py:86-96`, `566-574`).
15. **Report HMAC signs `report|task|comment`, not the URL.** 32 hex chars,
    constant-time compare; the same secret signs access/proceed/setup
    (`report/store.py:14-36`, `approvals.py:231-246`, `intake.py:31-37`).
16. **Verification receipt signatures use canonical JSON.** `sort_keys` +
    compact separators + `ensure_ascii=False`; any other encoding produces a
    different signature (`verification.py:390-417`).
17. **Prompt text is part of the contract.** 24 prompt units, overridable via a
    512 KiB JSON store with atomic `0600` writes; the CLI invocation appears in
    agent-facing docs (`prompts.py:62-514`, `527-610`).
18. **Positions are floats and move validates finiteness.** NaN/inf/negative
    positions are rejected with 400; SQLite stores REAL ordering
    (`server.py:1222-1242`, `sqlite.py:249-260`).
19. **`/api/kanban/stop` is a legacy alias.** It delegates to the same service
    call and always discards `text` (`server.py:1294-1296`).
20. **The webhook catch-all is any unmatched POST.** It verifies the provider
    signature, returns 401/400/503, and enqueues only
    `task.comment.created` from non-bot authors (`server.py:1314-1345`).
21. **`ensure_setup` is the live migration engine, not just a seeder.** Every
    start and reconcile tick it seeds missing standard columns and workflow
    labels, swaps a legacy Planning/Need Action order in place, moves cards out
    of retired lists before deleting them, purges retired built-in labels, and
    marks `Done` as closed. A port must reproduce all of it idempotently, never
    only the first-boot seed (`sqlite.py:788-876`, `641-695`, `697-730`,
    `736-753`, `868-875`).
22. **Bridge artifacts are excluded via `<git-common-dir>/info/exclude`, not
    `.gitignore`.** `.kanban-attachments/` and `.agents/` are appended to the
    repository's shared exclude file so neither shows up as dirty; a worktree's
    own `.git/worktrees/<name>/info/exclude` is not where they land
    (`belphegor/agent_output.py:24`, `belphegor/workspace.py:953-975`,
    `belphegor/runner.py:806-809`).
23. **Reports are written differently from every other store.** `save_report`
    writes `json.dumps` output with `ensure_ascii=True`, no trailing newline,
    and non-atomically (direct `write_text`, two files, no temp file or `0600`
    chmod), unlike config, prompts, and verification receipts
    (`report/store.py:38-51`, `config.py:364-387`, `prompts.py:574-610`).

---

## 7. Not verified in this pass

| Item | Status |
| --- | --- |
| Frontend `npm test` result and bundle rebuild time | unverified (not run; out of docs scope) |
| Live OpenCode SSE event payload field names beyond the dispatch mapping | partially verified (`opencode_live.py:210-340`) |
| Console per-page JavaScript endpoint usage | unverified (pages are static shells + prebuilt bundle) |
| Production traffic characteristics, DB size, or run concurrency observed in the field | unverified (no live instance inspected) |
