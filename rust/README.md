# belphegord — Rust daemon

The serving binary for Belphegor. It implements the board read/write routes
(`POST /api/kanban/cards`, `/edit`, `/delete`, `/comments`, `/move`, `/labels`,
`/links`, `/audit`, `/pr-sync`, `/attachments`, plus interrupt/stop and the
transcript/activity routes), the attachment download (`GET /api/kanban/attachment`),
the boards overview (`GET /api/boards`), the maintenance writes (`POST /api/settings`,
`POST /api/boards`, `POST /api/service`, `GET`/`POST /api/prompts`,
`POST /api/prompts/reset`, `POST /api/prompts/card`, `POST /api/tasks/delete`), the
prompt preview (`GET /api/prompts/preview`), the Phase 4a signed-link/report routes,
the runner, lifecycle reconcile/recovery loop, real worktree provisioning, the
webhook catch-all, and `--init-config`. **Deployment switch landed:** `install.sh`
builds `belphegord` with `cargo build --release --locked` and installs
`~/.local/bin/belphegord`; the systemd unit runs it and `run.sh` runs the Rust
daemon. The Python production tree is removed; the Python parity oracle
(`tests/` and `tools/parity/`) is archived under `archive/python-oracle/` for one
release (backlog card `1797339465509551571`) and is not part of current checks
or runtime. Parity scripts cited below are archived reference paths only.

## Works now
- `GET /health` → `{ok, board, agent, version}` (`server.py:503-507`).
- `GET /api/status` → `{ok, board, agent, version, trigger_label, max_concurrent,
  run_timeout, shutting_down, uptime_sec, active_jobs, repos, board_url, config_path,
  env_path, pricing}` in that order (`server.py:508-529`), GET-only with the same JSON
  headers, a bare `404` for HEAD/PUT/PATCH/DELETE/OPTIONS, and `POST` falls through
  to the webhook catch-all. `board` is `"builtin"`, `board_url`
  `"/kanban"`, `repos` the sorted names from the preview route's repo discovery,
  `config_path`/`env_path` the resolved TOML/legacy-env paths, `active_jobs` the
  runtime map shared with the runner, `shutting_down` set by the OS shutdown
  signal (Ctrl-C/SIGTERM) and read by the webhook catch-all, and `uptime_sec` monotonic process
  uptime (`Instant`; the clock-derived value is masked in parity). `pricing` is
  `get_pricing_overview`'s `{cached_models_count, cache_age_sec, cache_fetched_at,
  cache_stale, configured}` over the startup settings snapshot, sharing the same
  pricing cache/live-refresh path as `/api/models` (live refresh runs via `curl` when a
  pricing URL is enabled; the cache file remains authoritative when stale/offline). Parity:
  `python3 archive/python-oracle/tools/parity/status_parity.py` (4/4 scenarios).
- `GET /api/tasks?force=1` → `{root, exists, total_bytes, count, dirs: [{name, size_bytes, mtime}]}`
  (`server.py:534-537`, `overview.py:100-111`, `ui_backend/tasks.py:40-87`): direct children of
  `paths.tasks_root` (`BELPHEGOR_TASKS_ROOT`, default `~/workspace/kanban-tasks`) sorted by name.
  A real child directory contributes its recursive size — symlinks are neither followed nor
  counted, unreadable entries are skipped — plus `int(st_mtime)`; child files add to `total_bytes`
  only, and a symlinked child is skipped entirely. A missing root answers `exists: false` with
  zeroes. `root` is the resolved absolute path (`Path.resolve()`), and `force` only bypasses
  Python's 15 s cache, so this port accepts it and walks every request.
- `GET /api/logs` → `{recent_logs: [{session_id, size_bytes, mtime}]}`, or with `?id=` a single
  `{session_id, total_lines, lines}` (`server.py:576-590`, `ui_backend/logs.py:12-61`). The list
  is every `*.jsonl` file under `<paths.state_root>/logs` (`BELPHEGOR_STATE_ROOT`, default
  `~/.local/share/belphegor`), newest mtime first, at most 30; a missing directory is `[]` and a
  symlinked `*.jsonl` counts as the file it points at. `id`
  must match `^[A-Za-z0-9_.-]+$` (else `400 {"error": "Invalid session_id"}`), is stripped, and may
  not resolve outside the logs dir through a symlink — including a dangling one, whose target
  cannot be proven inside (`400 {"error": "Invalid log path"}`); a
  missing log is `404 {"error": "Log not found: <id>"}`. The tail is the last
  `max(1, min(1000, tail))` lines (default 200, an unparseable `tail` also 200) split like
  `str.splitlines()`, with invalid UTF-8 replaced. Both routes are GET-only (`POST` falls
  through to the webhook catch-all, and HEAD/PUT/PATCH/DELETE/OPTIONS answer a bare `404`).
  Both answer `application/json; charset=utf-8` + `Cache-Control: no-store`.
- `GET /api/prompts` / `POST /api/prompts` / `POST /api/prompts/reset` /
  `POST /api/prompts/card` (`server.py:559-566`, `848-885`, `belphegor/prompts.py`):
  GET answers `{path, units, cards}` directly, with the 24 units in schema order
  (`{id, group, title, description, placeholders, default_text, text,
  is_overridden, structural}`) and the stored per-card extras in insertion order.
  The three POSTs save one override (`{ok, unit}`), reset one unit or every unit
  when `all is true` (`{ok, path, units, cards}`), and save/blank-delete a card
  extra (`{ok, cards}`). The store is the Python JSON contract — missing, corrupt
  or non-object files read as empty, overrides/cards keep only string values,
  `json.dumps(ensure_ascii=False, indent=2, sort_keys=True) + "\n"` bytes, a
  `0600` atomic temp+rename, a 64 KiB unit/card cap and a 512 KiB store cap, and
  placeholder names validated against the unit's allowed set. Bodies use
  `_read_json_body` (1 MiB cap, `Invalid JSON body:` prefix, empty body `{}`), all
  errors are `400 {"error": …}`. Writes parity:
  `python3 archive/python-oracle/tools/parity/prompts_parity.py` (39/39 cases).
- `POST /api/boards` (`server.py:903-917`, `overview.py:119-178`): `200 {"ok":
  true, "board": {id, name, url, columns, card_count}, "path": …, "mode": …}`.
  `POST /api/boards` accepts `mode` only for creation (it is board-bound, not
  per-card). `scratch` boards write the 7 standard columns plus the trigger
  label into the board DB and point `path` at the tasks root; `worktree` boards
  `git init -b main` + an initial commit (or `git clone` when `git_url` is set)
  under `paths.repos_root` (`BELPHEGOR_REPOS_ROOT`, default
  `~/workspace/belphegor/repos`) before the same DB rows, `path` naming the repo.
  A duplicate board name, an existing repo dir and a bad name/mode are `400`
  with Python's text; a failed git step cleans the directory and answers
  `400 {"error": "git failed: …"}`; a truthy non-string `git_url` is the
  `500 {"error": "'int' object has no attribute 'strip'"}` shape (a non-object
  body the same `AttributeError` style). The body is read with the declared
  `Content-Length` only, no 1 MiB cap, and `json.loads(body or "{}")`, so an
  empty body is `{}` and malformed JSON answers the decoder text directly.
- `POST /api/service` (`server.py:918-926`, `runtime.py:123-133`):
  `200 {"ok": true, "message": …}` for `restart`/`stop` (`str(... or
  "").strip().lower()`), else `400 {"error": "Unsupported service action: '<x>'"}`.
  `restart` sets the runtime shutdown reason to `reload` and exits `3` after active
  runs drain (systemd restarts it); `stop` uses `stop` and exits `0`. Both set the
  process `shutting_down` bit (`GET /api/status`, webhook `503`) and reject new work.
- `POST /api/tasks/delete` (`server.py:927-975`, `ui_backend/tasks.py:1-234`):
  one task dir (`200 {"ok": true, "deleted", "path", "freed_bytes",
  "tasks_overview"}`) or `all is true` (`"deleted"` list + `"failed"` list instead
  of `path`), with the fresh tasks overview last. Names are stripped and must be
  `[A-Za-z0-9][A-Za-z0-9._-]{0,255}` (`400 Invalid task directory name`), the
  resolved target must be a direct child (`400 Invalid task directory path`), a
  missing dir is `404 Task directory not found: <name>`, and a file or symlink
  target is skipped/refused exactly like Python; `all` deletes real child dirs
  only, skips files/symlinks, records per-child failures and prunes a linked
  worktree's main repo. Active-run refusals are `409` with Python's exact text,
  driven by a state-backed `runtime.active_jobs()` map that is **empty until the
  runner slice wires jobs** (tests seed it). The body is the declared
  `Content-Length` only, `json.loads(body or "{}")`, and any parse/decode error is
  the literal `400 {"error": "Invalid JSON body"}`; a non-object is
  `400 {"error": "Expected JSON object"}`.
- `GET /api/settings` → the 30 editable keys, and `GET /api/settings/meta` →
  `{env_path, config_path, values, secrets, restart_keys}` (`server.py:540-543`,
  `ui_backend/settings.py:27-84`, `settings_schema.py:54-315,324-470`): `values` carries the 42
  non-secret keys in schema order, `secrets` the two secret keys (`WEBHOOK_SECRET`,
  `OPENCODE_CONFIG_CONTENT`) as set/not-set booleans only — their values never enter the payload —
  and `restart_keys` the 26 restart-required keys, sorted. Per key the TOML file wins over process
  env; a missing, unreadable or invalid file (including a value Python's decoder raises on, such as
  `[runtime] port = "abc"`) drops the whole map back to env and still answers `200`. The snapshot is
  read once at startup and rebuilt after a successful `POST /api/settings`, so a write is visible to
  the next GET (see below); editing the file outside the API still needs a restart.
- `POST /api/settings` → `200 {ok, updated, restarting, restart_required,
  restart_keys}` (`server.py:816-847`, `ui_backend/settings.py:86-231`,
  `config.py:348-589`). The body is the declared `Content-Length` only, **no
  1 MiB cap**, and `json.loads` text direct (no `Invalid JSON body:` prefix);
  `data.settings` must be an object or `400 Expected JSON object with 'settings'`,
  and `data.restart` is Python truthiness, echoed as `restarting` without any
  restart. Validation runs in JSON insertion order — unknown/secret/read-only key,
  single-line, then the kind rules (select/bool/int/float/url/path/list/json/
  model) — before any file is read or written, and every rejection is
  `400 {"error": …}` with the config bytes untouched. A successful write updates
  `config.toml` atomically (`0600`, parent `0700` best-effort, comments/unknown
  tables kept), merges the values into the runtime env map and refreshes the
  settings snapshot so the next GET sees them. A **missing** config is created
  from schema defaults seeded with the legacy env file's known keys (retired
  `PLANKA_*` dropped, malformed values skipped), mirroring
  `config.load_config_env`. Settings/meta and the prompts routes are hand-gated
  (`GET` + `POST`, bare `404` otherwise) with the same JSON headers.
- `GET /api/tools` → `[{kind, description, state}]` (`server.py:538-539`, `tools/__init__.py:116-157`):
  re-reads the resolved `config.toml` on every request, so edits need no restart. A missing or
  invalid file, or a non-table `[tools]`, answers `[]`. Valid `[tools.<kind>]` tables and entries
  in a top-level inline `tools = {…}` table keep their declaration order (the `toml` parser runs
  with `preserve_order`, including nested inline tables such as `zeta = {…}`), while retired keys (`enabled`,
  `aws_readonly_profiles`, `ap_bin`), invalid kinds (`^[a-z0-9][a-z0-9_-]{0,31}$`) and non-table
  entries are skipped. `description` and `check` follow Python's `str(value or "")` (a nonempty
  TOML array such as `["x"]` renders as `"['x']"`, and floats follow Python `str()`'s shortest
  round-trip digits (including half-even decimal ties) and exponent thresholds such as `1e+20` /
  `1e-05`); `check` runs through
  `/bin/sh -c` with a 30 s timeout and stdin closed: an empty `check` means `enabled`; otherwise
  exit 0 is `enabled`, and a nonzero exit, timeout or spawn failure is `unavailable`. Rows carry
  no `variants` key, matching Python.
- `GET /api/models` → `{models, opencode_models, catalogs}` (`server.py:546-558`,
  `ui_backend/pricing.py:78-99`, `ui_backend/catalog.py`, `providers/pricing.py:87-159`): `q` is
  stripped and lowercased for a substring match over canonical model ids (only ids containing `/`
  are listed; bare-slug aliases are skipped); `limit` is parsed with the plain decimal `py_int`
  (`shortcut:` Python `int()` extras such as `_` separators and non-ASCII digits fall back to the
  default 2000 here), takes the first non-blank query value (blank values dropped like
  `parse_qs`, so `limit=&limit=2` uses 2), defaults to 2000 when blank or unparseable, then clamps
  to `1..2000` (`0`, `-5` -> 1; `2001` -> 2000). Rows are sorted `{id, openrouter_id, input_per_m,
  output_per_m}` with per-1M USD rates rounded to 4 decimals using Python's `round(x, 4)` tie
  behavior (not banker's rounding on an already-scaled `f64`). Pricing reads the disk cache
  (`<state_root>/openrouter-pricing-cache.json`) when fresh and refreshes stale/missing entries from
  the configured OpenRouter URL via a `curl` subprocess (`--max-time`/`--connect-timeout` 15 s,
  `[runtime] ssl_cert_file`/`SSL_CERT_FILE` passed as `--cacert`), writing the cache atomically (`0644`, Python-style JSON).
  The refreshed table is shared by the per-instance `AppState` memory cache, `/api/status`,
  `/api/models`, and model cost estimation; when the URL is `off`/disabled or the fetch fails, the
  stale cache is still served. Residual edges: cache JSON uses `ensure_ascii=False` (Python escapes
  non-ASCII model IDs), the timeout is enforced per subprocess rather than wall-clock end-to-end,
  and `curl` is assumed available on `PATH`. `opencode_models` runs
  `opencode models` via `BELPHEGOR_OPENCODE_BIN` or the configured `PATH` (timeout 1..60 s, default
  10 s), parses lines containing `/` after stripping `\r...\r`, caches fresh results in the
  per-process `AppState` (shared across requests), and falls back to the last-known-good catalog or
  the two default models on failure. `catalogs.opencode` reports provenance from that in-memory
  cache only: `{source: "binary"|"cache"|"default", refreshing, available, fetched_at, count}`;
  a cold binary failure starts a background retry (60 s timeout, matching Python) while a
  warm failure records a 30 s retry backoff and keeps the last-known-good catalog. `/api/tools` and
  `/api/models` are GET-only with a bare `404` for HEAD/PUT/PATCH/DELETE/OPTIONS while `POST`
  falls through to the webhook catch-all, and both routes use the same JSON headers as the other
  API routes. Query parsing
  matches Python's `parse_qs`: blank values are dropped (`q=&q=gemini` filters on gemini), the
  first non-blank value wins, values are percent-decoded, and `q=&limit=` falls back to defaults.
- `GET /api/prompts/preview?card_id=` → the new-session prompt payload in Python's key order
  `{system_prompt, task_prompt, card_extra, provider, wrapped_prompt, card_id, card_title, warning}`
  (`server.py:568-576`, `belphegor/prompt_build.py::preview_prompts`, `prompts.py`): `card_id` is
  stripped and blank/missing selects a synthetic example (`card_id: "123"`, `card_title:
  "Example task"`, warning mentioning the synthetic example) without reading the board. A
  present card loads its session-stripped title/description, labels in board order, pending
  user comments after the last bot comment, and the card's extra; without an approved plan
  (`run.started` with `kind: "implement"` in any `<state_root>/runs/<slug>/events.jsonl`) it
  uses plan-first ordering and plan summary, otherwise implement ordering and the repo summary.
  The workspace is derived read-only from the board mode/repo labels/repos root (worktree,
  multi-repo and scratch modes; legacy per-card mode labels are retired and ignored) with the
  Python fallback warning when derivation fails; provider wrapping matches Python (`opencode` `<bridge_instructions>`, `claude`
  `[claude --append-system-prompt]` + `[claude -p prompt]` with the Claude `max_turns = 100`
  limits note, others `system\n\ntask`). Preview errors answer `400 {"error": "<msg>"}` with
  the same headers, including `invalid task id` and `card <id> not found`; GET-only with `POST`
  falling through to the webhook catch-all and other methods a bare `404`. Known
  divergences: a workdir directory name containing glob metacharacters is matched literally
  rather than as a glob (`shortcut:` in `preview_support.rs`), and uncommon workspace/git IO
  failures may word their warning differently from Python's exception text. Parity:
  `python3 archive/python-oracle/tools/parity/prompt_preview_parity.py` (24/24 requests across `opencode`, `claude`
  and `corrupt_store` scenarios; `--python-only` pins the Python fixture alone).
- `GET /api/kanban/boards` → `{boards: [{id, name, url, columns, card_count}]}` (`sqlite.py:880-915`).
- `GET /api/kanban/board?board_id=` → `{id, name, columns, labels, cards, trigger_label, build_id}` (`server.py:598-612`); `board()` appends `trigger_label` after `cards` (`kanban.py:181-183`).
- `GET /api/kanban/card?card_id=` → `{card, runs, workspace}` (`server.py:613-623`, `sqlite.py:2084-2201`); `workspace` is filled by `workspace_ops.rs` (see *Overview and workspace*).
- Errors match Python: missing id → `400 {"error": "… is required"}`, unknown board/card → `400`, missing DB → `500` JSON.
- `POST /api/kanban/comments` → `200 {"ok": true}` (`server.py:1229-1240`, `sqlite.py:1215-1226`): one `comments`
  row (`author_kind='human'`, `author_username='you'`, 19-digit id, `…Z` timestamps) inside `BEGIN IMMEDIATE` on a
  read-write connection, board files left `0600` — secured right after opening like `_connect`, so a write that
  opens the board and is then rejected (unknown card) still leaves a `0644` board at `0600`. The body is the declared
  `Content-Length` only, as in `_read_json_body`: a
  missing or zero length reads as `{}` (so a chunked/no-length POST is a `400`, never a write) and the 1 MiB cap is
  enforced before reading. Same `400`s (required fields, unknown card, the malformed-JSON wordings listed below),
  same `403` for a foreign `Origin`, bare `404` for other methods; a missing board is the same `500` as the read
  routes, with no file or directory created.
- `POST /api/kanban/move` → `200 {"ok": true, "result": true|false}` (`server.py:1217-1242`,
  `kanban.py:853-868`, `sqlite.py:2251-2270`): `BEGIN IMMEDIATE` + one `UPDATE cards` (`list_id`,
  `position`, `updated_at` in the `…Z` seconds format), committed even when the answer is `false`
  (unknown card or list, or a target list on another board), board files left `0600`. `position` is
  optional: missing or `null` keeps the provider's `65536` default, otherwise it must be a finite
  non-negative JSON number, so a negative number, string, bool or container is the same
  `400 {"error": "position must be a finite non-negative number"}` (the serde-rejected `Infinity`
  literal is the malformed-JSON case in the divergences below). Same `403`/`404`/`400` gates.
- `POST /api/kanban/edit` → `200 {"ok": true, "card": <detail card>, "runs": [...], "workspace": <detail>}`
  (`server.py:1149-1168`, `kanban.py:548-573`, `sqlite.py:2279-2330`): the `kanban.edit_card` dict
  merged under `ok`, so the payload is exactly the `GET /api/kanban/card` body plus `ok` first.
  `card_id` is stripped and required, only the fields present are written, and the field gates run
  in Python's order: `title or description is required` → `{name} must be a string` →
  `invalid card_id` (`[A-Za-z0-9_-]{1,128}`) → `card title cannot be empty` →
  `description is too long` (over 20000 code points) → `card … not found`. One `BEGIN IMMEDIATE`
  updates only the given columns plus `updated_at` (the `…Z` seconds format), then the detail card
  is re-read after `COMMIT` on the same connection (outside the transaction); an unknown card rolls
  the write back. The title is stripped; the description is stored verbatim apart from Python's
  `_strip_session_tags` rstrip, and a session footer already on the row is re-attached exactly as
  written (a new description of `""` leaves just the footer), while a session tag sent in the new
  text is dropped. Same `403`/`404`/`400` gates and `0600` handoff as the other writes.
- `POST /api/kanban/delete` → `200 {"ok": true, "card_id": "<id>", "deleted": true}`
  (`server.py:1169-1180`, `kanban.py:651-681`, `sqlite.py:1063-1090`): `card_id` is
  `str(... or "").strip()`, so a missing/blank/falsy value is `400 {"error": "card_id is required"}`,
  a `[A-Za-z0-9_-]{1,128}` failure is `400 {"error": "invalid card_id"}`, and an unknown card is
  `404 {"error": "card <id> not found"}` without any purge. One `BEGIN IMMEDIATE` collects the
  card's attachment paths and deletes the `cards` row (labels/comments/checklists/checklist items/
  attachments/card links cascade), then after `COMMIT` unlinks only files inside the attachment
  store and prunes their empty prefix dirs; an out-of-store or missing path is ignored. Only after
  a real delete does the best-effort purge run: card reports and `.prs.json`, verification receipt,
  the card's prompt extra (other entries and `0600` mode kept), run journal, and task dirs (with
  linked-worktree prune); session logs are never touched. Same POST-only bare `404`, `403`
  foreign-`Origin` before body and database, 1 MiB declared-`Content-Length` and `0600`-on-open
  rules as the other writes.
- `POST /api/kanban/cards` → `200 {"ok": true, "card": <detail card>}` (`server.py:1133-1148`,
  `kanban.py:508-545`, `sqlite.py:2203-2249` + `add_label` `1246-1291`): the response card is the
  re-read detail card (the `GET /api/kanban/card` shape, `active`/`last_run_status` `null`), so
  labels are already visible. `board_id`/`list_id`/`title` are stripped and required, `labels` must
  be a list or `null`, `description` is stored verbatim (`str(... or "")`, no strip) and a title is
  capped nowhere. Optional `blocker_ids` (absent/null/`[]` none) is a list of non-empty strings,
  stripped and deduplicated in order; any non-list, non-string or blank entry is the one
  `400 {"error": "blocker_ids must be a list of non-empty strings"}`. One `BEGIN IMMEDIATE` writes
  the `cards` row (19-digit id, `…Z` seconds timestamps, `MAX(position)+1` in the list or `65536`
  for an empty one) plus one `card_labels` row per label, reusing a board label that matches
  case-insensitively or creating it at `MAX(position)+65536` with `4f7cff` as the default color,
  then validates each blocker like `/api/kanban/links` (unknown/invalid id → `404 {"error":
  "unknown card"}`, blocker on another board → `409 {"error": "cross board"}`) and inserts the
  `card_links` rows in that same transaction, so any failure rolls back the card, labels and links.
  The response card carries the resulting `blocked_by` links. An unknown list and a list on
  another board are the one `400 {"error": "list does not belong to the requested board"}`. Same
  `403`/`404` gates and `0600` handoff as the other writes; the trigger enqueue happens only after
  the commit succeeds.
- `POST /api/kanban/labels` → the four label actions (`server.py:1181-1216`, `kanban.py:696-726` +
  `807-836`, `sqlite.py:1246-1291` + `1324-1336` + `1338-1399`). `action` is
  `str(... or "add").strip().lower()`, so it defaults to `add` when absent or falsy (`null`, `false`,
  `0`, `""`, `[]`) and `edit`/`delete` are matched before any card field is read.
  `add`/`remove` answer `200 {"ok": true, "card": <detail card>, "runs": [...], "workspace": <detail>}`
  (`server.py:1303-1309`), the `POST /api/kanban/edit` body under `ok`; `edit` answers
  `200 {"ok": true, "label": {id, title, color}}` and `delete` `200 {"ok": true, "deleted": "<label_id>"}`
  (the id, not a bool). `card_id` and `title` are stripped, `title` is then the validated label title
  (required, at most 128 code points), and `add` turns `color` into
  `str(...).strip() or "4f7cff"` while only `add` type-checks it. `add` reuses a board label whose
  title matches case-insensitively (keeping that label's color) and otherwise creates one at
  `MAX(position)+65536`; the link is `INSERT OR IGNORE`, so a repeat attach is a no-op and neither
  the board label's nor the card's timestamps move. `remove` detaches every case-insensitively
  matching link and leaves the board label and its timestamps alone. Errors, in Python's order:
  `label_id is required` → `title or color is required` → `title must be a string`/`color must be a
  string` → `label title is required`/`label title is too long` → `invalid label color` (optional
  `#` plus 3, 4, 6 or 8 hex digits, empty clears it) → `a label with that name already exists` (any
  board collision except a case-only rename) → `action must be 'add' or 'remove'`; `invalid card_id`
  (`[A-Za-z0-9_-]{1,128}`) and `card … not found` are `400`, and an unknown label id is the
  provider's `KeyError` as `404 {"error": "'label … not found'"}` (the repr, quotes included).
  Bridge-managed names are refused with `400 {"error": "bridge-managed labels cannot be edited from
  the board"}`: attach/detach refuse the `model:`/`session:`/`access:`/`audit:` prefixes,
  `audited` and `audit-request` (`_BRIDGE_LABEL_RE`), while edit/delete also refuse `repo:` labels
  and the configured trigger label, and a rename may not mint any of those names. Same POST-only
  bare `404`, `403` foreign-`Origin` before body and database, 1 MiB declared-`Content-Length` and
  `0600`-on-open rules as the other writes; each action is one `BEGIN IMMEDIATE` (`ROLLBACK` on
  error) touching only `labels`/`card_labels`.
- `POST /api/kanban/links` → `200 {"ok": true, "card": <detail card>}` (`server.py:1254-1283`,
  `kanban.py:729-763` + `_link` `736-754`, `sqlite.py:1101-1136`): `card_id` is the blocked side
  and `blocker_id` the card it waits for, so `add` stores `(blocker_id, card_id)` and `remove`
  deletes that pair; the answer is the refreshed card of `card_id` (the `GET /api/kanban/card`
  card, `active`/`last_run_status` `null`, its `blocked_by`/`blocks` in
  `created_at, blocker_id, blocked_id` order). This is the one write that type-checks strictly
  (`server.py:1255-1266`): a non-string or blank `card_id`/`blocker_id`/`action`, or an `action`
  other than `add`/`remove` (case- and space-insensitive), is the one
  `400 {"error": "invalid request"}`. Then `kanban._link` runs in Python's order — `_ID_RE` on both
  ids and both cards resolved (`404 {"error": "unknown card"}`), a shared id
  (`409 {"error": "self link"}`), a blocker on another board
  (`409 {"error": "cross board"}`) — and `add` probes the graph inside its `BEGIN IMMEDIATE`
  (`409 {"error": "cycle"}`), walking the blocker chain with the provider's recursive CTE so the
  check and the insert share one transaction. `add` is `INSERT OR IGNORE` (a repeat add keeps the
  original `created_at`); `remove` never probes the graph and answers 200 even when no row matched.
  Only the `card_links` row is written (`created_at` in the `…Z` seconds format): no card timestamp
  moves. Same POST-only bare `404`, `403` foreign-`Origin` before body and database, 1 MiB
  declared-`Content-Length` and `0600`-on-open rules as the other writes.
- `POST /api/kanban/audit` → `200 {"ok": true, "card_id": "<id>", "queued": true}`
  (`server.py:1253-1258`, `kanban.py:916-941`, `audit.rs`): `card_id` is
  `str(... or "").strip()`, so blank/missing is `400 {"error": "card_id is required"}`; attaches the
  `audit-request` label idempotently, enqueues the card without moving it, and maps an invalid id to
  `400 {"error": "invalid card_id"}`, an unknown card to `400 {"error": "card <id> not found"}`
  (provider `ValueError` parity with `_kanban_error`), and a genuine board/provider failure to `500`.
  POST-only with a bare `404` for other methods, `403` for a foreign `Origin`, and the same 1 MiB
  body/origin/no-store rules as the other writes.
- `POST /api/kanban/pr-sync` → `200 {"ok": true, "card_id": "<id>", "links": [...],
  "pr_sync": {"last_checked_at": ..., "last_error": ...}}` (`server.py:1074-1122`): POST-only,
  cross-origin `403`, 1 MiB declared-body JSON parsing (`400 Expected JSON object` for non-objects),
  `card_id` (or truthy fallback `task_id`) validated with `reports.validate_id` (`400 card_id is
  required` / `invalid card_id`), unknown card `404 {"error": "card not found"}`, then a forced
  `pr_links::sync_pr_links` over the card's preview workspace/cwd and best-effort `PrRepoCtx`,
  saving the sidecar under `<state_root>/reports/<card>.prs.json`; unexpected failures answer
  `500 {"error": "PR sync failed"}`. Tokens/gh stderr stay redacted in the returned metadata.
- `POST /api/kanban/attachments` → `200 {"ok": true, "attachment": {id, name, is_image,
  size_bytes, url}}` (`server.py:1025-1063`, `kanban.py:1163-1249`, `sqlite.py:1675-1756`): a
  raw-body upload framed by the declared `Content-Length` only (a missing or blank header is `0`,
  so a chunked/no-length POST is the required-field `400`), capped at
  `runtime.MAX_ATTACHMENT_BYTES` — `BELPHEGOR_MAX_ATTACHMENT_MB` (default `100`, in MiB; not the
  1 MiB JSON-body cap) — with
  `413 {"error": "attachment exceeds the maximum allowed size (N bytes)"}` answered before any
  byte is read. `card_id` and `name` come from the query string and are `strip`ped; an
  unparseable or negative length is `400 {"error": "Invalid Content-Length header"}`, an empty
  field or body `400 {"error": "card_id, name and file data are required"}`, a bad `_ID_RE`
  `400 {"error": "invalid card_id"}` and an unknown card (the provider's `ValueError`)
  `400 {"error": "card … not found"}`. `name` is reduced to a basename (`\` counts as `/`),
  control characters are dropped, whitespace and trailing dots stripped, the extension capped at
  16 and the rest at 120 code points (empty → `attachment`), and an extensionless name then takes
  `mimetypes.guess_extension` for its `Content-Type` (`clipboard` + `image/png` →
  `clipboard.png`); the row/response name is the first 128 code points. The stored MIME type is
  the name suffix, then the first 32 magic bytes, then the display name
  (`sqlite.py:173-203`), so an unknown binary stays `application/octet-stream` and only the five
  raster types are `is_image`. Bytes land at `<attachments_dir>/<id[:2]>/<id>`: the root and
  prefix dir are `0700`, the file goes through a `.<id>.<n>` temp beside it (fsync, `0600`,
  rename, `0600` again) and a failed row write removes it; the `attachments` row (`kind='file'`,
  empty `url`, absolute `storage_path`, 19-digit id, `…Z` seconds stamp) is one `BEGIN IMMEDIATE`.
  Same POST-only bare `404`, `403` foreign-`Origin` before body and database, and `0600`-on-open
  board rules as the other writes. Divergences: an unparseable `Content-Length` over a real
  socket is hyper's framing-level `400` before the handler (Python's JSON 400 is only reachable
  for a well-framed request); only Python's builtin `mimetypes` table is replicated (no host
  `/etc/mime.types`), and the two tables disagree on 37 suffixes — `.xml` is `text/xml` (host
  `application/xml`), `.bat/.c/.h/.sh/.pl` are `text/plain` (host `text/x-*`), `.rtf` is
  `text/rtf` (host `application/rtf`), `.pot` is `application/vnd.ms-powerpoint` (host
  `text/plain`), `.vcf` is `text/x-vcard` and `.m3u` `application/vnd.apple.mpegurl`; the reverse
  lookup an extensionless upload uses can therefore pick a different office suffix (`text/plain`
  → `.pot` on a host whose `/etc/mime.types` shadows `.txt`, where the builtin table gives
  `.txt`), while every inline raster type — and so `is_image` — agrees on both tables; and the
  directory is never fsynced (as in Python); the `/tmp/kb-upload-*` copy Python makes before the
  provider is skipped.
- `GET /api/kanban/attachment?id=` → the one smart download endpoint (`server.py:703-775`,
  `sqlite.py:1758-1790`, `belphegor/web/attachment_preview.py`): `id` is stripped and required
  (`400 {"error": "id is required"}`), a `_ID_RE`-invalid id is
  `400 {"error": "invalid attachment id"}`, and an unknown id, a `kind='link'` row or a
  `storage_path` without a file answer `404 {"error": "attachment not found"}`; a stored row size or
  the real file size over `runtime.MAX_ATTACHMENT_BYTES` is
  `400 {"error": "attachment exceeds the maximum allowed size"}`. The MIME type is the stored
  non-generic one, else the first 32 magic bytes, else the display-name suffix, never empty. With no
  flag, the five raster types + PDF + `text/plain` are `inline` with their stored type (parameters
  kept), `text/html`, `application/xhtml+xml` and `image/svg+xml` are `inline` under
  `Content-Security-Policy: sandbox allow-scripts allow-popups`, and every other type gets a
  self-contained preview page (`text/html; charset=utf-8`, `Cache-Control: no-store`, `nosniff`, no
  `Content-Disposition`): escaped `<pre>` text for text-ish types (JSON/XML/JS/YAML/CSV/TSV/Markdown
  and any other `text/*`, capped at 200_000 characters with a "Preview truncated" note) or the
  filename/MIME/size plus a "No inline preview" note for binaries, always with a
  `?id=…&download=1` link. `download=1` (also `true`/`yes`/`on`, case- and space-insensitive) forces
  `attachment` and downgrades active content to `application/octet-stream`; the legacy `inline=1` is
  accepted and ignored. Byte-serving responses (inline and forced download) carry `Content-Length`,
  `X-Content-Type-Options: nosniff`, an ASCII `filename=` plus RFC 5987 `filename*=UTF-8''…`
  disposition, and no `Cache-Control`; preview pages answer `text/html; charset=utf-8` with
  `Cache-Control: no-store` and `nosniff`, and no `Content-Disposition`. GET only: HEAD, PUT,
  DELETE and OPTIONS answer the bare `404`, while POST falls through to the webhook catch-all.
  Parity: `python3 archive/python-oracle/tools/parity/attachment_parity.py` (49/49 requests).
- Non-API routes (`server.py:427-503`, `console/assets.py:44-73`): `GET /`, `/ui`, `/board`, `/board/...` →
  `302 Location: /kanban` with `Content-Length: 0` (POST `/board*` redirects too); `GET /static/<path>`
  and the four root icon aliases serve the console assets with Python's content-type map and
  `Cache-Control: no-cache`; traversal, encoded `..`, absolute, backslash and NUL paths get Python's
  `404` + `not found` body. Root defaults to the repo `console/static` next to the crate, overridable
  with `BELPHEGOR_STATIC_DIR`. Unmatched `POST`s and console/static `POST`s go to the webhook
  catch-all; signed routes only handle GET/POST when the query string is present (Python's
  `startswith("/access?")` etc.), so `/access`, `/proceed`, `/setup` and `/report` POSTs without a
  query also reach the webhook.
- `GET /kanban`, `/boards`, `/tools`, `/tasks`, `/prompts`, `/logs` → the console shell from
  `console/layout.py` plus each page body/scripts from `console/pages/*.py`, byte-identical to
  `console.render()` (`rust/tests/fixtures/console/*.html` are the Python output). Headers are
  `200` + `Content-Type: text/html; charset=utf-8` + `Content-Length`, no `Cache-Control`
  (`server.py:201-213`); the version pill is read per request through `config::version()`, and
  `/kanban` links `/static/kanban/assets/app.css` only when that asset exists under the static root.
- `GET /settings` → the same shell with the body spliced from `rust/assets/settings.html` (the
  exact `<main>` slice of `console.render("settings")`, no trailing newline), same headers, plus
  `/static/pages/settings.js`.
- JSON bytes match `json.dumps` (default separators, `ensure_ascii=True`), key order included; `rust/tests/http.rs` asserts the ordered key set of every response and of each snapshot card.

## Phase 3 runner
- **Writes that enqueue:** `POST /api/kanban/cards` (trigger label requested or present),
  `POST /api/kanban/comments` (piercing follow-up), `POST /api/kanban/move` (landing in
  `planning`/`doing`/`need action`/`to-do`), and `POST /api/kanban/labels` (`add` with the exact
  trigger title). `POST /api/kanban/delete` refuses with 409 while an audit/turn is live, drains
  queued work, re-checks, then deletes and resets the liveness cache.
- **Run control:** `POST /api/kanban/interrupt` (`{card_id, text?}`) steers a fresh turn or stops
  with no text and answers `{ok, card_id, delivery, comment_id}`; `/api/kanban/stop` is the legacy
  stop that ignores `text` after the type check. Both are POST-only, 403 cross-origin, 400 for a
  bad id/empty or oversized text, 409 for `no live run`/audit.
- **Live state:** snapshot cards get `active`; card detail/edit/label/link responses get `active`,
  `last_run_status` (newest journal status), Python-shaped `runs` (active/queued entry plus the
  attached session run) and the `workspace_ops` detail object.
- **Transcripts:** `GET /api/kanban/transcript` (paged, `after`/`limit`/`tail`/`updated_after`),
  `GET /api/kanban/transcript/stream` (`text/event-stream`, snapshot → entry → done with a 15 s
  `: ping`, no `Content-Length`), `GET /api/kanban/activity` (`{card_id, runs, nodes, available}`).
  Activity nodes carry per-agent `skills_used` (extracted from each node's completed skill tool
  calls), shown as chips in the Agents tab tree and transcript header.
- **Modules:** `runner.rs`, `jobs.rs`, `runtime.rs`, `journal.rs`, `liveness.rs`, `process.rs`,
  `agent_output.rs`, `task_model.rs`, `routing.rs`, `workspace_ops.rs`, `questions.rs`,
  `report_store.rs`/`report_summary.rs`, `approvals_format.rs`, `activity.rs`,
  `transcript_stream.rs`, `live_transcript.rs`, `providers/{common,claude,opencode,opencode_live}.rs`.
- **Parity:** `cargo test --test runner` replays `tests/fixtures/journal_parity.json` and
  `tests/fixtures/transcript_parity.json`, kills a real process group, and exercises the
  interrupt/stop/delete matrix. `python3 archive/python-oracle/tools/parity/runner_parity.py` runs both fixture
  `--check` scripts plus the runner suite.
- **Known gaps:** see *Not implemented / not wired* at the bottom; Phase 5 wired PR link sync,
  merge-follow-up normalization, verification receipts, runner-side attachment sync/upload,
  intake, one-run access cleanup, auto-PR access, report payloads and the git commit/push DONE
  gates. Activity uses a fixed 3600 s run timeout.

## Phase 4a signed links and reports
- **Signed pages:** `/access`, `/proceed`, `/setup` use the exact standalone
  `access_page` shell/theme and Python status/page contracts (400 malformed, 403 bad
  signature, 404 missing card, 409 stale/session-started, 200 confirm/action); POST
  approves/denies access, queues `do it` for proceed, applies repo/custom-path intake and
  edits/comments. `/api/kanban/access` mirrors the JSON action route with Python key
  order (`ok`/`flash` or `error`), headers, body validation and cross-origin `403`.
- **Reports:** `/report` GET/POST renders the standalone report page (rich Markdown,
  Q&A form, attachments, PR links/sidecar merge, follow-ups, access block, closed-report
  409) and applies all actions (`submit`, `proceed`, `proceed_defaults`, `free_reply`,
  `mark_done`, `audit`) via `reports.rs`. `/api/kanban/report` GET returns
  `{report, url}` / `{report}` with Python key order, and POST returns
  `{ok, flash}`/`{error}` with matching validation, closed `409` and cross-origin `403`.
  Reports no longer append a `Skills used` footer; legacy trailing footers are hidden at
  display time in report detail and the standalone page without editing stored JSON.
- **Markdown & SVG:** `markdown.rs` ports `report/markdown.py` and the page inline
  renderer: headings, lists, tables, images, autolinks, footnotes-style constructs,
  Q&A cleanup, PR link helpers and fenced `svg`/`diagram-design` XML parsing, sanitizing
  and deterministic serialization (data-URI SVG), matching Python bytes.
- **Crypto & receipts:** `report_store.rs` and `approvals_format.rs` implement HMAC-SHA256
  (stdlib-free, byte-exact for UTF-8 and long keys); report/access/proceed/setup links
  carry the first 32 lowercase hex chars, while verification receipts sign canonical
  sorted compact UTF-8 JSON with the full 64-hex HMAC. Verification is constant-time and
  signatures/secrets are never logged or echoed in responses. `verification.rs` ports the
  signed-document/canonical-bytes/receipt-filename helpers; `report_store.rs` saves/loads
  `{task}_{comment}.json` + `_latest.json` with Python's `indent=2`, key order and
  `ensure_ascii` escaping.
- **Tests & parity:** `cargo test --test signed_crypto` checks embedded Python vectors
  (all four link formats, long keys, unicode, receipt canonical JSON/HMAC) and inline
  tests pin page hashes, Q&A/PR helpers and report actions. Cross-language and route
  parity: `python3 archive/python-oracle/tools/parity/signed_reports_parity.py` (default build+compare,
  `68/68 cases OK`, includes Python-link-on-Rust, Rust-report-URL-in-Python and crypto
  checks; `--python-only` is `66/66`).
- **Known limitations:** PR sidecars are read/merged into report detail by the Rust report routes
  and written by the runner / `POST /api/kanban/pr-sync`; verification receipts are captured,
  injected into the next prompt and saved by the runner. Canonical JSON uses serde number
  formatting, so exotic non-integral float receipt payloads could differ from Python's float
  formatting.

## Phase 4b/5 modules

### Audit and notifications (`audit.rs`, `notifications.rs`)
- Ports `belphegor/audit.py`: `request_audit` / `audit-request` service, dossier assembly
  (scratch, single-repo, multi-repo, git base/diff/bounded complaints), `VERDICT_RE` parsing and
  flag filtering, `audited`/`audit:<flag>` labels, cost/usage summary formatting, and Claude/OpenCode
  transcript/subagent-audit extraction in the providers. `runner.rs::handle_rt` calls
  `audit::maybe_audit` for an `audit-request` card, and `POST /api/kanban/audit` exposes the
  request service. `notifications.rs` ports `notifications.py` (`BELPHEGOR_NOTIFY`, `notify-send`
  argv, truncation) and is called from the runner/audit paths.
- Tests/parity: `cargo test --test audit` replays `tests/fixtures/audit_parity.json` (verdict,
  dossier, usage formatting, provider extraction) and service/board effects;
  `python3 archive/python-oracle/tools/parity/audit_parity.py` checks the fixture and Rust replay.

### Webhook catch-all (`webhook.rs`)
- Ports `server.py:1314-1345`: unmatched POSTs read the declared `Content-Length` body, lowercase
  headers, call the provider `parse_webhook` seam (401 `PermissionError`, 400 other errors), answer
  `503` while shutting down (set by `main.rs` on SIGTERM/Ctrl-C or by `POST /api/service`), and otherwise `200` empty; parsed
  events enqueue the task unless a bot comment is filtered. It also preserves Python's signed-route
  `startswith("/access?")` rule and `POST /board*` redirect. `get_only` registers every GET-only
  JSON/console route so POST reaches the webhook while HEAD/PUT/PATCH/DELETE/OPTIONS stay a bare
  `404`. Only the built-in polling-only provider (`parse_webhook` returns `None`) is wired; external
  provider parsers can install via `set_webhook_parser`.
- Tests/parity: `cargo test --test webhook` covers fixture branches, method gates, shutdown and
  parser seam; `python3 archive/python-oracle/tools/parity/webhook_parity.py` compares live Python and Rust handlers.

### Overview and workspace (`overview.rs`, `workspace_ops.rs`, `preview_support.rs`)
- `GET /api/boards` ports `overview.boards_overview` (`boards`, `unlinked_repos`, `repos_root`,
  `tasks_root`, `standard_columns`, `error`) while `POST /api/boards` keeps board creation.
  `workspace_ops.rs` ports `kanban._workspace_for`: board-bound worktree/scratch/multi-repo
  resolution, git dirty/ignored file classification, branch and path selection; it fills the
  `workspace` field of card detail/edit/label/link responses (with `workspace.mode` taken from
  the card's board) and shares discovery helpers with `preview_support.rs`.
  `workspace_ops::ensure_task_workspace` / `prepare_workspace` provision real
  single-repo/multi-repo worktrees and scratch repos (`OwnedRepoCtx` keeps source repo paths;
  preview derivation stays read-only), used by both runner runs and audits.
- Tests/parity: `cargo test --test overview` and `python3 archive/python-oracle/tools/parity/boards_parity.py` (live
  Python/Rust diff over a seeded DB, repos and task directories).

### Verification receipts (`verification.rs`)
- Ports `belphegor/verification.py`: `VERIFICATION:` reply parsing/check limits, one-line prompt
  blocks, receipt filename sanitization, canonical signed envelopes/HMAC, deterministic git tree
  hashing/digests (tracked/untracked/modes/symlinks/ignored/bounded reads), receipt capture,
  `0600` save/load/clear persistence.
- Tests/parity: `cargo test --test verification` replays `tests/fixtures/verification_parity.json`;
  `python3 archive/python-oracle/tools/parity/verification_parity.py` re-captures the fixture and runs the Rust test.
  The runner loads/injects the short receipt block before the reply recap, captures and saves a
  receipt on trustworthy `STATUS: DONE` (`runner_completion` integration test).

### PR links core (`pr_links.rs`)
- Ports `belphegor/pr_links.py`: PR URL parsing/normalization/find/repo, canonical comment URL,
  link merging/earliest-sighting, sidecar load/save (`<reports_dir>/<task>.prs.json`, `0600`,
  atomic, indent/sort/ensure_ascii false, legacy bare list), secret redaction and `GH_TOKEN` env
  handling, remote URL parsing, branch/PR query collection, `should_sync`, `sync_pr_links` and
  `sync_stale_pr_links` over the injected `gh` command. Runtime parameters (`reports_dir`,
  `tasks_root`, `env`, `now`) are explicit so the runner/reconcile wiring can pass a config snapshot.
- Tests/parity: `cargo test --test pr_links`; `python3 archive/python-oracle/tools/parity/pr_links_parity.py` checks the
  deterministic fixture (all fixture links carry explicit `first_seen_at` timestamps so reruns do
  not drift). Wired into the runner (sync, report payload, canonical `Merge PR #N` follow-up),
  lifecycle reconciliation (`sync_late_pr_links`) and `POST /api/kanban/pr-sync`.

### Bootstrap (`bootstrap.rs`)
- Ports `config_bootstrap.py`: `ensure_config`/`init` create or repair `config.toml` from
  `config.example.toml` (fallback `render_empty_config`), `0600` file in a `0700` dir, generate
  missing `WEBHOOK_SECRET` / `BELPHEGOR_PUBLIC_URL`, keep comments/unknown sections and env-only
  installs. `belphegord --init-config` runs `bootstrap::init()`, prints `Config ready: …` /
  `Console: …`, and exits `0` on success or `1` on error; `--help` lists the flag.
- Tests/parity: `cargo test --test bootstrap`; `python3 archive/python-oracle/tools/parity/bootstrap_parity.py` compares
  clean subprocess runs (files, modes, env, `init` stdout, failure cases) with Python. A binary
  installed outside the checkout falls back to the embedded `config.example.toml` template when
  the build-tree template is missing.

## Phase 5 runner completion, lifecycle and deployment

### Runner completion (`runner.rs`, `git_gates.rs`, `tools.rs`, `approvals_format.rs`, `agent_output.rs`, `board_ops.rs`)
- Loads/injects the short verification receipt block before the reply recap, captures/saves a
  signed receipt on a trustworthy `STATUS: DONE`, and gates repo-card completion via
  `git_gates::commits_ahead` / `unpushed_commits` (never-pushed/dirty branches stay in Need Action;
  protected live branches are never renamed; plan-only runs reject tracked changes).
- Collects/saves/reports PR links in the canonical report payload, normalizes merge follow-ups to
  `Merge PR #N`, adds auto-PR access requests (per-tool `opens_pr`), resolves declarative tool
  credentials/`gh` fence env, performs one-run `access:*` cleanup, syncs inbound/outbound card
  attachments, emits notifications and writes the complete report payload
  (`followups`/`pr_links`/`pr_sync`/`attachments`/access fields).
- Intake hook in `handle_rt`: sessionless new cards requiring target/config prompt get the
  `### ⚙️ Configure this run` comment, move to Need Action and notify; repo keyword replies attach
  `repo:<name>` and continue to the normal turn.
- Tests/parity: `cargo test --test runner_completion` replays `tests/fixtures/runner_completion.json`
  (access reasons, tool credentials/flags/fence env, git gate counts, attachment boundary, fake
  provider end-to-end run); `python3 archive/python-oracle/tools/parity/runner_completion_parity.py`.

### Lifecycle, intake and worktrees (`lifecycle.rs`, `intake.rs`, `runtime.rs`, `workspace_ops.rs`)
- `lifecycle.rs` ports `ensure_setup` (7-column convergence, labels seeded, retired labels purged,
  legacy list migration), `list_triggered_tasks`, `recover_interrupted` (placeholder repair,
  queued-card return, orphan journal closure, audit intent restore), `needs_work`,
  `reconcile_once`/`reconcile_loop`, `force_stop`, and `sync_late_pr_links`. `main.rs` spawns the
  reconcile loop on startup; `runtime.rs` tracks shutdown reason/drain flag, exit code (3 reload,
  0 stop) and service actions.
- `intake.rs` ports visibility/intake checks, prompt text/link generation and repo keyword reply
  handling. `workspace_ops.rs` provisions real worktrees via `OwnedRepoCtx` while keeping
  read-only preview derivation for `/api/prompts/preview` and `/api/kanban/pr-sync`.
- Shutdown handling in `main.rs` drains active runs on SIGINT/SIGTERM or service action, logs the
  active jobs, and a second signal forces `lifecycle::force_stop` (SIGKILL + interrupt markers);
  exits with the runtime exit code.
- Tests/parity: `cargo test --test lifecycle --test intake --test worktree` replay
  `tests/fixtures/lifecycle_parity.json`; `python3 archive/python-oracle/tools/parity/lifecycle_parity.py --check`.

### Deployment switch
- `install.sh` requires `cargo` (not Python/`uv`), builds `cargo build --release --locked`,
  installs `~/.local/bin/belphegord` (`0755`), links `~/workspace/belphegor`, runs
  `belphegord --init-config`, and installs/enables the user service; `belphegor.service` runs
  `belphegord` with `Restart=on-failure` / `RestartForceExitStatus=3` and
  `TimeoutStopSec=180`; `run.sh [--release]` runs the Rust daemon (debug `cargo run` or installed
  release binary): exit `0` stops, exit `3` restarts immediately, and any other non-zero exit
  restarts after 5 s. `install.sh` stages the binary atomically beside `~/.local/bin/belphegord`
  and skips service enable with a message when `systemctl` is absent. `rust/tests/install.rs`
  (`cargo test --test install`) covers the installer in a fake `$HOME` with stub `cargo`/`systemctl`
  and failing `python3`/`uv` stubs; `./install.sh` remains the real-HOME smoke.

## Shadow mode (historical, archived Python oracle)
While the Python bridge was still serving, `BELPHEGOR_BACKEND=rust` kept Python serving and sent
the same JSON `GET` read routes to `BELPHEGOR_SHADOW_URL` over a daemon thread, logging only
non-empty diffs (`DIFF <path>` at warning; fetch failures log `ERROR shadow <path>: …`). That
comparison now exists only in the archived oracle under `archive/python-oracle/` and is not used
by `belphegord` or part of current checks.

## Run
```bash
cargo run -p belphegord -- --port 8788   # bind defaults to 127.0.0.1
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test                               # unit + HTTP + integration suites
cargo test --test install                # fake-$HOME installer smoke test
```
Point at a board with `BELPHEGOR_BOARD_DB` or `[paths] board_db` in `$BELPHEGOR_CONFIG_FILE` (TOML wins over env, `config.py:237-242`); `[runtime] bind`/`port` set the flag defaults.

## Console fixtures
`rust/tests/fixtures/console/*.html` are frozen byte snapshots from the former `console.render("<page>")`
with only the version pill's value masked to `__VERSION__`, which `rust/tests/http.rs::expected_console`
substitutes with `config::version()`. The Python console tree has been removed; these committed fixtures
and `rust/assets/settings.html` (the `<main>` slice of the former settings page, no trailing newline) are
now static test assets. `/kanban` carries the `app.css` link because the built bundle is committed under
`console/static/kanban`. Update the fixture/asset bytes together with the serving HTML when intentionally
changing console markup; no Python regeneration step is part of current checks.

## Version metadata
`build.rs` bakes `VERSION` plus git metadata (`<base>+build.<commit-count>.<short-sha>[.dirty]`,
matching the former `version.py`) into the binary, so serving a request never spawns git. **Rebuild after every
commit** to refresh it: `cargo build` reruns whenever `VERSION`, the resolved git ref/`HEAD`, or the
git index changes. Set `BELPHEGOR_VERSION_BUILD=off` (or `0`/`false`/`no`) at build time to bake the
bare base; set it at runtime to serve the bare base even from a metadata-bearing binary.

## Not implemented / not wired
The Rust daemon is the only deployed backend (`install.sh`, systemd unit, `run.sh`); the Python
production tree is removed and the archived oracle under `archive/python-oracle/` is kept for one
release (rollback tag `python-oracle-final` at commit `19bc0f9`, the last Python-serving
main merge before PR #181 moved serving to Rust; its old `install.sh`/unit uses `uv run bridge.py`). Remaining honest gaps in the Rust
port:
- Pricing: `rust/src/catalog.rs` / `rust/src/providers/common.rs` own the pricing and model-catalog
  paths and now share a live OpenRouter refresh (via `curl`, 15 s timeout, stale/cache fallback,
  Python-style cache write) across `/api/status`, `/api/models` and cost estimation; a cold
  `opencode models` binary failure also starts the background catalog retry. Residual edges: cache
  JSON uses `ensure_ascii=False` for non-ASCII model IDs, the timeout is per subprocess rather than
  wall-clock end-to-end, and `curl` must be on `PATH`.
- External webhook provider parsers are not ported (only the built-in polling-only provider and
  the `set_webhook_parser` seam; no non-builtin provider is shipped).
- There is no source-file mtime watcher auto-reload in `belphegord`; use `POST /api/service`
  (`restart`) or `systemctl --user restart belphegor`, which exits `3` and is restarted by systemd
  (`Restart=on-failure`) and `run.sh` (immediately for `3`, after 5 s for any other non-zero; `0`
  stops). `bump_version.py` remains an optional Python dev helper; rebuild/reinstall after
  version changes.
- Audit, runner completion, lifecycle/intake/worktrees, PR sync, verification, bootstrap,
  overview/workspace and webhook seam are ported and wired as described above; the archived oracle
  is reference for parity tests only. Card/comment `body_html` uses the full `markdown.rs` port. Read
  routes open `SQLITE_OPEN_READ_ONLY`; write routes and workspace inspection open/read the board as
  needed.

## Known divergence (parity gaps to close before shadow mode)
- **Audit workspace provisioning (now implemented):** `workspace_ops::prepare_workspace` provisions
  real git worktrees/repos via `ensure_task_workspace`, so runner runs and audits on repo cards use
  provisioned worktrees like Python (falling back to the preview path with a warning on error).
- **`active` on snapshot cards (now implemented):** Python stamps live run state (`run`/`plan`/`audit`/`queued`)
  in `kanban._apply_active` (`kanban.py:134-160`); the Rust board/card routes read the shared runner
  state and stamp `active`, `last_run_status`, `runs` and the `workspace_ops` detail.
- **HTTP methods:** Python answers a bare `404` for HEAD/PUT/PATCH/DELETE/OPTIONS on every path
  (`server.py:453-466`) and hands `POST` to the webhook catch-all (`server.py:1314-1345`). Rust
  now registers GET-only routes through `webhook::get_only`, so POST reaches the webhook (200 empty
  for the built-in polling-only provider) while HEAD/PUT/PATCH/DELETE/OPTIONS stay a bare `404`;
  signed routes require a query string for GET/POST and otherwise fall through/404; `POST /board*`
  redirects to `/kanban`. The write routes (`cards`, `edit`, `delete`, `comments`, `move`, `labels`,
  `links`, `audit`, `pr-sync`, `attachments`, board create, `service`, task delete,
  signed-link/report POSTs) are method-gated by hand (`POST` only, bare `404` otherwise). The
  remaining method gap is
  Python's `401`/`400` for non-builtin webhook parsers, which can be installed through the seam
  but no external provider parser is ported.
- **Malformed JSON wording:** `python_json_error` (`api.rs`) translates serde's
  common messages — `expecting value`, `key must be a string`, `trailing characters`,
  a missing `:`/`,`, and the empty-input cases — into Python's
  `json.JSONDecodeError` text and positions. These families still keep serde's
  wording (or reject at a different point) and are real `DIFF`s against Python:
  a trailing comma in an object (`trailing comma` vs `Illegal trailing comma before
  end of object`), a truncated literal such as `tru`, a bare exponent `1e`,
  an invalid string escape (`invalid escape` vs `Invalid \escape`), a UTF-8 BOM
  (`Expecting value` vs `Unexpected UTF-8 BOM (decode using utf-8-sig)`),
  non-UTF8 bytes (serde's `invalid utf-8 sequence` vs Python's codec message; the
  raw-`json.loads` maintenance routes do format the common codec cases like
  CPython but `_read_json_body` keeps serde's wording) and
  a truncated object after a value (`EOF while parsing an object` vs
  `Expecting ',' delimiter`). Python's `json` also accepts the bare constants
  `NaN`, `Infinity` and `-Infinity`; serde rejects them, so those are `400` here
  where Python stores `nan`/`inf` as text (for a `position` Python reads `inf`
  and then rejects it with the position message; this port answers the
  malformed-JSON `400` instead, and neither writes).
- **`Origin` with an unusable port:** `urlsplit(...).port` raises an unhandled
  `ValueError` in `_cross_origin_write`, so Python drops the connection without an
  answer; this port returns `403` (`split_url` treats the URL as foreign), which
  fails closed.
- **Numbers written as text:** `str()` on a Python number is not what serde prints.
  `{"text": 1e-7}` stores `1e-7` here, Python stores `1e-07`; an integer literal too
  large for `i64`/`u64` falls back to `f64`, so digits past its 2^53 precision are
  lost (`123456789012345678901234` becomes `1.2345678901234567e+23`) while Python
  keeps big ints exact. Marked with a `shortcut:` comment at the conversion in
  `py_text`; a client that sends numbers rather than strings for `card_id`/`text`
  hits this.
- **Float formatting:** Rust's `serde_json` writes `1e16`, `json.dumps` writes `1e+16`, so a
  large/exponential `position` differs byte-wise.
- **Create side effects:** implemented. The route enqueues when the trigger label was requested or
  is present and stamps the response after enqueueing, so `active`/`runs` read `"queued"` while the
  card waits for a slot.
- **Label attach atomicity:** Python attaches each label in its own `_write` and logs a failed one
  (`kanban.py:519-523`), keeping the card and the labels already attached. This port attaches them
  in the create transaction, so a label write error rolls the whole card back (a `500`) instead of
  leaving a partially labeled card.
- **Comment write side effects:** implemented: a successful comment enqueues a piercing follow-up
  run, like `kanban.comment` (`kanban.py:936-937`).
- **Move side effects:** Python's `kanban.move_card` (`kanban.py:853-868`) likewise invalidates the
  snapshot cache and enqueues a run when the card lands in an action column (`to-do`/`todo`,
  `planning`, `doing`, `need action`). This route now enqueues the same way after reading the
  landing column.
- **Edit side effects and `runs`:** Python's `kanban.edit_card` (`kanban.py:572`) drops the snapshot
  cache, which lives in the Python reader, so nothing is invalidated here. Its response's `runs`
  comes from the run journal (`kanban.py:426-442`) and `workspace` from `workspace_ops.rs`.
- **Label side effects and `runs`:** Python's `kanban.add_label` (`kanban.py:708`) enqueues a run
  when `add` attaches the trigger label, and all four label actions drop the snapshot cache
  (`kanban.py:709,725,825,835`). Adding the trigger label enqueues a run; `add`/`remove` carry the
  runner `runs` and `workspace` overlays.
- **Link side effects:** Python's `kanban._link` (`kanban.py:753`) only drops the snapshot cache
  after a link write; that cache lives in the Python reader (Phase 3), so nothing is invalidated
  here. A link write starts no run in either backend.
- **Delete busy gate (409) and cache side effects:** Python `kanban.delete_card`
  (`kanban.py:651-689`) drains queued work, then refuses with `409` and
  `an audit is running; wait for it to finish` for a live audit, or
  `stop the running turn before deleting this card` for a live/claimed turn or registered
  processes, and afterwards resets the liveness cache. `delete_card_busy` now uses the runner's
  liveness/jobs/process registry and the route answers those `409`s; only Python's snapshot-cache
  invalidation has no Rust equivalent (the Rust reader has no snapshot cache).
- **Attachment side effects:** Python's `kanban.upload_attachment` (`kanban.py:1245`) also drops
  the snapshot cache, which lives in the Python reader (Phase 3), so nothing is invalidated here;
  an upload starts no run in either backend.
- **Service actions (now wired):** `runtime.request_service_action` (`runtime.py:123-133`)
  sets the runtime shutdown flag/reason and the process `shutting_down` bit; `main.rs` waits for
  active runs to drain and exits `3` for `reload` / `0` for `stop` (matching Python). Second
  SIGINT/SIGTERM forces active processes down via `lifecycle::force_stop`. The only remaining gap
  is Python's source-change auto-reload watcher.
- **Settings write cache invalidation:** Python's write also updates `runtime.ENV` and drops the
  pricing/catalog caches the Settings page reads. This port merges the values into its env map and
  rebuilds the settings snapshot, so both GET routes reflect the write; pricing state is cached per
  `AppState`/process and is not explicitly invalidated on settings writes. The config file itself is
  byte-identical to Python's (same renderer), modes included.
- **Active-run state:** `runtime.active_jobs()` (task id -> `run`/`plan`/`audit`) is shared
  between the Rust runner/job manager, `POST /api/tasks/delete`, delete busy gates and
  `/api/status`, so live runs are visible and the `409` refusals are reachable.
- **Board create side effects:** Python clears its `_BOARDS_CACHE` after a successful create and the
  tasks cache after a task delete (`overview.py`). Those caches live in the Python reader, and this
  port walks/re-reads per request, so there is nothing to invalidate; the rows and directories are
  identical.
- **Per-request connection:** every read request opens a read-only connection, which creates `-wal`/`-shm`
  sidecars next to the DB. It fails on an unwritable board directory, and a WAL that needs recovery
  requires a writer (Python's provider holds one). Fix before shadow mode.
- **`/api/tasks`, `/api/logs` and `/api/models` inputs:** the `tail`/`limit` queries go through a
  plain decimal parse, so Python's `int()` extras (`_` separators, non-ASCII digits) fall back to
  200 (`tail`) or 2000 (`limit`) here (`py_int` `shortcut:` note); the recent-log list stats each
  file once, where Python stats twice and would list size `0` for a file deleted between the two
  calls; and an empty `[paths] tasks_root`/
  `state_root` value falls through to the default here, where `Path(ENV.get(...))` would mean the
  process cwd (the same empty-value convention every key in `config.rs` already follows).
- **Whitespace on the read path:** Python's `str.strip()`/`str.rstrip()` also trims U+001C–U+001F
  (`str.isspace()` takes them, `char::is_whitespace` does not). The write path goes through
  `db::py_strip`/`db::py_rstrip` (`is_py_space`) for every title, description and `card_id` strip
  and rstrip, so those match Python; trims that only shape a read still use Rust's `trim()`
  (`list_name` in the board snapshot, a comment's `body_text`, the Markdown subset), which keeps a
  separator control at the edge as text.
- **Attachment GET:** an unmatched `POST` now reaches the webhook catch-all (200 empty for the
  built-in provider). Python's `501 {"error": "attachments are not supported by this
  board"}` branch is unreachable here because the built-in provider always implements
  `attachment_bytes`. And the NFKD folding behind the ASCII `filename=` fallback covers Latin-1 +
  Latin Extended-A (U+00A0–U+017F) only, so a compatibility character outside that range is dropped
  from the plain name instead of expanded; the RFC 5987 `filename*` parameter still carries the
  exact UTF-8 name.
- **Prompt preview workspace derivation:** a workdir directory name containing glob
  metacharacters is matched literally instead of as a glob (`preview_support.rs` `shortcut:`
  comment), and uncommon workspace/git IO failures can word the fallback warning differently
  from Python's exception text.
