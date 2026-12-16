// API contract types for the /api/kanban/* endpoints.
// The backend integrator exposes exactly this shape.

export type ActiveRun = "run" | "plan" | "audit" | "queued" | null;

/** Board vs. grouped list presentation in the /kanban shell. */
export type BoardViewMode = "board" | "list";

export interface CardLabel {
  id: string;
  title: string;
  color?: string | null;
}

export interface BoardSummary {
  id: string;
  name: string;
  url?: string | null;
  /** Column names in display order. */
  columns: string[];
  card_count: number;
  /** Optional live hint if a board provider adds it; otherwise the UI probes. */
  active_count?: number | null;
}

export interface BoardColumn {
  id: string;
  name: string;
  type?: string | null;
}

/** A linked card in a dependency list (blocked-by or blocks). */
export interface CardLink {
  id: string;
  title: string;
  list_name: string;
  done: boolean;
}

export interface Card {
  id: string;
  title: string;
  description?: string | null;
  list_id: string;
  list_name: string;
  position?: number | null;
  /** The board may return a numeric string or a number. */
  index?: number | string | null;
  done?: boolean;
  has_session?: boolean;
  session_id?: string | null;
  labels?: CardLabel[];
  active?: ActiveRun;
  // Optional extras the backend may include for tiles; rendered when present.
  checklist_total?: number;
  checklist_done?: number;
  checklist_count?: number;
  /** Total comments on the card, including bot/agent replies. */
  comment_count?: number;
  branch?: string | null;
  /** Newest journaled run status, e.g. NEEDS_INPUT. */
  last_run_status?: string | null;
  /** Cards that block this one. */
  blocked_by?: CardLink[];
  /** Cards this one blocks. */
  blocks?: CardLink[];
}

/** Per-status counts for the sampled paths of a dirty workspace. */
export interface DirtySummary {
  modified?: number | null;
  added?: number | null;
  deleted?: number | null;
  untracked?: number | null;
}

export interface Workspace {
  mode?: string | null;
  path?: string | null;
  branch?: string | null;
  head?: string | null;
  /** null/absent means the backend could not determine the git state. */
  dirty?: boolean | null;
  /** Number of uncommitted paths; older backends omit it. */
  dirty_count?: number | null;
  /** Sampled uncommitted paths (the backend caps the sample). */
  dirty_files?: string[] | null;
  /** Breakdown of the uncommitted paths by git status. */
  dirty_summary?: DirtySummary | null;
}

export interface CardComment {
  id: string;
  author?: string | null;
  is_bot?: boolean;
  body_text?: string | null;
  body_html?: string | null;
  /** ISO creation timestamp; absent on older backend responses. */
  created_at?: string | null;
  /** True for the configured board user; null when the backend cannot resolve it. */
  is_self?: boolean | null;
}

export interface ChecklistItem {
  id: string;
  text: string;
  done?: boolean;
}

export interface Checklist {
  name: string;
  items: ChecklistItem[];
}

export interface Attachment {
  id: string;
  name: string;
  is_image?: boolean;
  /** null/0 means the size is unknown; the Files tab hides it instead of showing "0 B". */
  size_bytes?: number | null;
  url?: string | null;
}

/** Response from POST /api/kanban/attachments (raw binary upload). */
export interface UploadResponse {
  ok: boolean;
  attachment: Attachment;
}

export interface CardDetail extends Card {
  body_html?: string | null;
  comments?: CardComment[];
  checklists?: Checklist[];
  attachments?: Attachment[];
  workspace?: Workspace | null;
}

export interface BoardData {
  id: string;
  name: string;
  columns: BoardColumn[];
  cards: Card[];
  /** Full board label snapshot; falls back to card-derived labels when absent. */
  labels?: CardLabel[];
  /** Agent trigger label configured for this board, shown in the create picker. */
  trigger_label?: string | null;
  /** Workspace mode for every card on this board ("worktree" | "scratch"). */
  mode?: string | null;
  /** Bundle identity of the JS this tab loaded; injected by the bridge on each response. */
  build_id?: string;
}

export interface BoardsResponse {
  boards: BoardSummary[];
}

export interface CardResponse {
  card: CardDetail;
  runs?: Run[];
  workspace?: Workspace | null;
}

/** Body of POST /api/kanban/edit; omitted fields are left unchanged. */
export interface UpdateCardInput {
  card_id: string;
  title?: string;
  description?: string;
}

export interface UpdateCardResponse {
  ok: boolean;
  card: CardDetail;
  runs?: Run[];
  workspace?: Workspace | null;
}

/** Response from POST /api/kanban/delete; a card that is already gone is a 404. */
export interface DeleteCardResponse {
  ok: boolean;
  card_id: string;
  deleted: boolean;
}

export interface Run {
  run_id: string;
  session_id?: string | null;
  status?: string | null;
  agent?: string | null;
  model?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  /** 1-based position within the card's run history (oldest = 1). */
  index?: number | null;
  /** Total number of runs known for the card, when the backend can count them. */
  total?: number | null;
  /** Why the run started: plan, implementation, follow-up, resume, or a new session. */
  kind?: string | null;
  /** Human-readable title for the run (usually derived from the triggering comment). */
  label?: string | null;
  /** Raw trigger description, used when no label is available. */
  trigger?: string | null;
  /** Short summary of the run's outcome or work. */
  summary?: string | null;
  /** Comment that triggered the run, when available. */
  comment_id?: string | null;
  /** Git footer recorded at run completion (workdir/branch/commit). */
  git_footer?: string | null;
  /** Number of journaled events for the run. */
  event_count?: number | null;
  /** True when the turn was cancelled by Interrupt/Stop; never report it live. */
  interrupted?: boolean;
  /** How the turn was cancelled: steering text (`steer`) or a plain stop (`stop`). */
  interrupt_reason?: string | null;
  /** Unfinished run older than the run timeout; must never look live. */
  stalled?: boolean;
}

export interface TokenCounts {
  input?: number | null;
  output?: number | null;
  cache_read?: number | null;
  cache_write?: number | null;
}

export interface ActivityNode {
  id: string;
  parent_id?: string | null;
  /** Run that spawned this node; null when the backend cannot attribute it. */
  run_id?: string | null;
  name: string;
  kind?: string | null;
  /** Agent role (e.g. `main`, `explore`, `reviewer`); falls back to `kind`. */
  role?: string | null;
  /** Lifecycle state; nodes of an interrupted run may report "cancelled". */
  state?: string | null;
  model?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  tokens?: TokenCounts | null;
  cost_usd?: number | null;
  has_transcript?: boolean;
  /** Skills loaded/used by this agent, when the backend reports them. */
  skills_used?: string[] | null;
}

export interface ActivityResponse {
  card_id: string;
  runs: Run[];
  nodes: ActivityNode[];
}

export interface TranscriptEntry {
  seq: number;
  /** Stable identity for streamed entries whose text grows in place. */
  key?: string;
  /** True once the entry is final; live streamed rows keep this false. */
  done?: boolean;
  /** True while the backend is still appending to this entry. */
  live?: boolean;
  ts?: string | null;
  role?: string | null;
  kind?: string | null;
  tool?: string | null;
  status?: string | null;
  text?: string | null;
  summary?: string | null;
}

export interface TranscriptResponse {
  node_id: string;
  entries: TranscriptEntry[];
  next_cursor?: number | null;
  /** Millisecond watermark of the newest entry update, for incremental polls. */
  next_updated_at?: number | null;
  done?: boolean;
  available?: boolean;
  /** True when the response came from a live stream (SSE). */
  live?: boolean;
}

export interface NewCardInput {
  board_id: string;
  list_id: string;
  title: string;
  description?: string;
  /** Board labels to attach at creation; omitted or empty means none. */
  labels?: Array<{ title: string; color?: string | null }>;
  /** Existing cards that block the new one; omitted or empty means none. */
  blocker_ids?: string[];
}

// Run report / Q&A contract ------------------------------------------------

/** Compact report pointer used to decide whether a card has a report at all. */
export interface ReportSummary {
  comment_id: string;
  title: string;
  status: string;
  saved_at?: string | null;
}

export interface ReportSummaryResponse {
  report: ReportSummary | null;
}

export interface ReportQuestionOption {
  label: string;
  recommended?: boolean;
}

export interface ReportQuestion {
  id: string;
  prompt: string;
  options: ReportQuestionOption[];
  multi?: boolean;
}

export interface ReportAttachment {
  name: string;
  url: string;
  is_image?: boolean;
}

/** One pull request announced during a run and saved with its report. */
export interface PrLink {
  url: string;
  /** Optional display label; falls back to repo/number, then the URL. */
  label?: string | null;
  repo?: string | null;
  branch?: string | null;
  title?: string | null;
  number?: number | string | null;
  /** PR state from `gh` (open/merged/closed), when known. */
  state?: string | null;
  source?: string | null;
  first_seen_at?: string | null;
  announced?: boolean | null;
}

/** Result of an explicit PR-link refresh (`POST /api/kanban/pr-sync`). */
export interface PrSyncResponse {
  ok: boolean;
  card_id: string;
  links: PrLink[];
  pr_sync?: Record<string, unknown> | null;
}

/** Open access request surfaced inside the report panel. */
export interface ReportAccess {
  items: string[];
  reason?: string | null;
  still_open: boolean;
}

/** Reader-first summary shown at the top of new reports. */
export interface ReportGlance {
  outcome: string;
  next_action: string;
}

/** Full report payload rendered inside the card drawer's slide-over panel. */
export interface ReportDetail {
  task_id: string;
  comment_id: string;
  title: string;
  status: string;
  mode?: string | null;
  phase?: string | null;
  agent_name?: string | null;
  model?: string | null;
  git_footer?: string | null;
  saved_at?: string | null;
  body_html?: string | null;
  /** True only for reports generated in the reader-first format. */
  reader_first?: boolean;
  /** At-a-glance summary for reader-first reports; null on historical ones. */
  glance?: ReportGlance | null;
  attachments?: ReportAttachment[];
  questions?: ReportQuestion[];
  /** Pull requests announced during the run (normalized, safe URLs). */
  pr_links?: PrLink[];
  /** PR-sync metadata saved with the report; `{}` on older reports. */
  pr_sync?: Record<string, unknown> | null;
  /** Manual follow-up items; these still route the card to Need Action. */
  followups?: string[];
  access?: ReportAccess | null;
  still_open: boolean;
}

export interface ReportResponse {
  report: ReportDetail;
  /** Signed standalone `/report?...` URL, shown as a secondary link. */
  url?: string | null;
}

/** One question's chosen option labels plus an optional free-form note. */
export interface ReportAnswer {
  selected: string[];
  note?: string;
}

export type ReportAction =
  | "submit"
  | "proceed"
  | "proceed_defaults"
  | "free_reply"
  | "audit"
  | "mark_done";

export interface ReportActionInput {
  card_id: string;
  comment_id: string;
  action: ReportAction;
  answers?: Record<string, ReportAnswer>;
  reply_text?: string;
}

export interface ReportActionResponse {
  ok: boolean;
  flash?: string | null;
}

/** In-place approval of an access request comment. */
export interface AccessActionInput {
  card_id: string;
  comment_id: string;
  action: "approve" | "deny";
  items?: string[];
}

export interface AccessActionResponse {
  ok: boolean;
  flash?: string | null;
}
