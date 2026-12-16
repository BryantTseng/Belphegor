import type {
  AccessActionInput,
  AccessActionResponse,
  ActivityResponse,
  BoardData,
  BoardsResponse,
  CardComment,
  CardDetail,
  CardLabel,
  CardResponse,
  DeleteCardResponse,
  NewCardInput,
  PrSyncResponse,
  ReportActionInput,
  ReportActionResponse,
  ReportResponse,
  ReportSummaryResponse,
  TranscriptResponse,
  UpdateCardInput,
  UpdateCardResponse,
  UploadResponse,
} from "./types";
import type { InterruptDelivery } from "./utils";

export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** Only same-origin /api routes are allowed; no external requests. */
function assertApiPath(path: string): void {
  if (!path.startsWith("/api/") || path.startsWith("//")) {
    throw new ApiError(`Refusing non-API request: ${path}`, 0);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  assertApiPath(path);
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  if (init?.body != null) headers.set("Content-Type", "application/json");
  let res: Response;
  try {
    res = await fetch(path, { ...init, headers, credentials: "same-origin" });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError("Network error talking to the agent console", 0);
  }
  const raw = await res.text();
  let data: unknown = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch {
      data = null;
    }
  }
  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "error" in data
        ? String((data as { error: unknown }).error)
        : raw.slice(0, 200) || res.statusText;
    throw new ApiError(detail || `Request failed (${res.status})`, res.status);
  }
  if (data === null) throw new ApiError("Invalid JSON response", res.status);
  return data as T;
}

export interface Signal {
  signal?: AbortSignal;
}

export function getBoards(signal?: AbortSignal): Promise<BoardsResponse> {
  return request<BoardsResponse>("/api/kanban/boards", { signal });
}

export function getBoard(boardId: string, signal?: AbortSignal): Promise<BoardData> {
  const qs = new URLSearchParams({ board_id: boardId });
  return request<BoardData>(`/api/kanban/board?${qs.toString()}`, { signal });
}

export function getCard(cardId: string, signal?: AbortSignal): Promise<CardResponse> {
  const qs = new URLSearchParams({ card_id: cardId });
  return request<CardResponse>(`/api/kanban/card?${qs.toString()}`, { signal }).then((res) => ({
    ...res,
    // The backend returns `workspace` as a sibling of `card`; fold it into the
    // card so the drawer can keep reading `card.workspace`.
    card: { ...res.card, workspace: res.card.workspace ?? res.workspace ?? null },
  }));
}

export function createCard(input: NewCardInput): Promise<CardResponse> {
  return request<CardResponse>("/api/kanban/cards", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

/** Update a card's title and/or description (description may be empty). */
export function updateCard(input: UpdateCardInput): Promise<UpdateCardResponse> {
  return request<UpdateCardResponse>("/api/kanban/edit", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

/** Permanently delete a card (queued cards are drained by the bridge). */
export function deleteCard(cardId: string): Promise<DeleteCardResponse> {
  return request<DeleteCardResponse>("/api/kanban/delete", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId }),
  });
}

/** Attach an existing board label (or create a new one) to a card. */
export function addCardLabel(
  cardId: string,
  title: string,
  color?: string | null,
): Promise<UpdateCardResponse> {
  return request<UpdateCardResponse>("/api/kanban/labels", {
    method: "POST",
    body: JSON.stringify({
      card_id: cardId,
      action: "add",
      title,
      ...(color ? { color } : {}),
    }),
  });
}

/** Detach a label from a card (the board label itself is kept). */
export function removeCardLabel(cardId: string, title: string): Promise<UpdateCardResponse> {
  return request<UpdateCardResponse>("/api/kanban/labels", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId, action: "remove", title }),
  });
}

/** Rename and/or recolor a board label; it applies to every card carrying it. */
export function editBoardLabel(
  labelId: string,
  patch: { title?: string; color?: string | null },
): Promise<{ ok: boolean; label: CardLabel }> {
  return request<{ ok: boolean; label: CardLabel }>("/api/kanban/labels", {
    method: "POST",
    body: JSON.stringify({
      action: "edit",
      label_id: labelId,
      ...(patch.title !== undefined ? { title: patch.title } : {}),
      // "" clears the color; the route rejects a null/non-string color.
      ...(patch.color !== undefined ? { color: patch.color ?? "" } : {}),
    }),
  });
}

/** Delete a board label everywhere; every card that carried it loses it. */
export function deleteBoardLabel(labelId: string): Promise<{ ok: boolean; deleted: string }> {
  return request<{ ok: boolean; deleted: string }>("/api/kanban/labels", {
    method: "POST",
    body: JSON.stringify({ action: "delete", label_id: labelId }),
  });
}

/** Add a dependency: `blockerId` blocks `cardId`. */
export function addCardLink(
  cardId: string,
  blockerId: string,
): Promise<{ ok: boolean; card: CardDetail }> {
  return request<{ ok: boolean; card: CardDetail }>("/api/kanban/links", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId, blocker_id: blockerId, action: "add" }),
  });
}

/** Remove a blocking link between two cards. */
export function removeCardLink(
  cardId: string,
  blockerId: string,
): Promise<{ ok: boolean; card: CardDetail }> {
  return request<{ ok: boolean; card: CardDetail }>("/api/kanban/links", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId, blocker_id: blockerId, action: "remove" }),
  });
}

export function moveCard(
  cardId: string,
  listId: string,
  position?: number,
): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>("/api/kanban/move", {
    method: "POST",
    body: JSON.stringify({
      card_id: cardId,
      list_id: listId,
      ...(position !== undefined ? { position } : {}),
    }),
  });
}

export function addComment(cardId: string, text: string): Promise<{ comment: CardComment }> {
  return request<{ comment: CardComment }>("/api/kanban/comments", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId, text }),
  });
}

/** How the bridge applied an interrupt request. */
export interface InterruptRunResponse {
  delivery: InterruptDelivery;
  /** The comment created for the delivered text, when there is one. */
  comment_id?: string | null;
}

/**
 * Hand the main session a message while it is running. The bridge interrupts
 * the current turn and delivers `text`, or queues it when the card is busy.
 */
export function interruptRun(cardId: string, text?: string): Promise<InterruptRunResponse> {
  return request<InterruptRunResponse>("/api/kanban/interrupt", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId, ...(text ? { text } : {}) }),
  });
}

/** Stop the running turn; the bridge parks the card in Need Action. */
export function stopRun(cardId: string): Promise<InterruptRunResponse> {
  return request<InterruptRunResponse>("/api/kanban/stop", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId }),
  });
}

/** Clear the card's stored session so the next turn starts a fresh one. */
export function resetSession(cardId: string): Promise<{ ok: boolean; card_id: string }> {
  return request<{ ok: boolean; card_id: string }>("/api/kanban/reset-session", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId }),
  });
}

/**
 * Upload a single attachment as raw bytes. Deliberately bypasses `request()`,
 * which forces `Content-Type: application/json`; the endpoint expects the
 * File body and its own MIME type.
 */
export async function uploadAttachment(cardId: string, file: File): Promise<UploadResponse> {
  const qs = new URLSearchParams({ card_id: cardId, name: file.name });
  const path = `/api/kanban/attachments?${qs.toString()}`;
  assertApiPath(path);
  let res: Response;
  try {
    res = await fetch(path, {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": file.type || "application/octet-stream",
      },
      body: file,
      credentials: "same-origin",
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError("Network error uploading attachment", 0);
  }
  const raw = await res.text();
  let data: unknown = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch {
      data = null;
    }
  }
  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "error" in data
        ? String((data as { error: unknown }).error)
        : raw.slice(0, 200) || res.statusText;
    throw new ApiError(detail || `Upload failed (${res.status})`, res.status);
  }
  if (!data || typeof data !== "object" || !("attachment" in data)) {
    throw new ApiError("Invalid upload response", res.status);
  }
  return data as UploadResponse;
}

export function getActivity(cardId: string, signal?: AbortSignal): Promise<ActivityResponse> {
  const qs = new URLSearchParams({ card_id: cardId });
  return request<ActivityResponse>(`/api/kanban/activity?${qs.toString()}`, { signal });
}

/** Latest report pointer for a card (or `report: null` when it has none). */
export function getReportSummary(
  cardId: string,
  signal?: AbortSignal,
): Promise<ReportSummaryResponse> {
  const qs = new URLSearchParams({ card_id: cardId });
  return request<ReportSummaryResponse>(`/api/kanban/report?${qs.toString()}`, { signal });
}

export function getReport(
  cardId: string,
  commentId: string,
  signal?: AbortSignal,
): Promise<ReportResponse> {
  const qs = new URLSearchParams({ card_id: cardId, comment_id: commentId });
  return request<ReportResponse>(`/api/kanban/report?${qs.toString()}`, { signal });
}

/** Submit a report review action (answers, defaults, reply, audit or done). */
export function submitReport(input: ReportActionInput): Promise<ReportActionResponse> {
  return request<ReportActionResponse>("/api/kanban/report", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

/** Shape of POST /api/kanban/audit; the backend may add extra fields. */
export interface AuditRequestResponse {
  ok: boolean;
  [key: string]: unknown;
}

/**
 * Ask the bridge to run an on-demand, read-only audit for a card.
 *
 * Audits are no longer triggered by a column move, so the drawer's Audit
 * button and the report panel call this directly. Re-auditing is always
 * allowed; the backend decides whether a run is already in flight.
 */
export function requestAudit(cardId: string): Promise<AuditRequestResponse> {
  return request<AuditRequestResponse>("/api/kanban/audit", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId }),
  });
}

/** Force a PR-link refresh for a card (late/manual PR discovery). */
export function refreshPrLinks(cardId: string): Promise<PrSyncResponse> {
  return request<PrSyncResponse>("/api/kanban/pr-sync", {
    method: "POST",
    body: JSON.stringify({ card_id: cardId }),
  });
}

/**
 * Approve or deny an access request comment in place (no new tab). With
 * `items`, only those items are decided; without it, the whole request is.
 */
export function submitAccess(input: AccessActionInput): Promise<AccessActionResponse> {
  return request<AccessActionResponse>("/api/kanban/access", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function getTranscript(
  cardId: string,
  nodeId: string,
  after: number,
  limit = 200,
  signal?: AbortSignal,
  tail = false,
  updatedAfter?: number | null,
): Promise<TranscriptResponse> {
  const qs = new URLSearchParams({
    card_id: cardId,
    node_id: nodeId,
    after: String(after),
    limit: String(limit),
  });
  if (tail) qs.set("tail", "1");
  // Incremental polls pass the last known update watermark so the backend can
  // re-deliver entries that were streamed in place. Baselines leave it unset.
  if (typeof updatedAfter === "number" && updatedAfter > 0) {
    qs.set("updated_after", String(updatedAfter));
  }
  return request<TranscriptResponse>(`/api/kanban/transcript?${qs.toString()}`, { signal });
}

/**
 * Server-sent events URL for a live transcript. The page opens an EventSource
 * against it and closes it as soon as the backend reports `done`.
 */
export function transcriptStreamUrl(
  cardId: string,
  nodeId: string,
  after = 0,
  limit = 200,
): string {
  const qs = new URLSearchParams({
    card_id: cardId,
    node_id: nodeId,
    after: String(after),
    limit: String(limit),
  });
  return `/api/kanban/transcript/stream?${qs.toString()}`;
}

export const queryKeys = {
  boards: ["kanban", "boards"] as const,
  board: (boardId: string) => ["kanban", "board", boardId] as const,
  card: (cardId: string) => ["kanban", "card", cardId] as const,
  activity: (cardId: string) => ["kanban", "activity", cardId] as const,
  transcript: (cardId: string, nodeId: string) =>
    ["kanban", "transcript", cardId, nodeId] as const,
  reportSummary: (cardId: string) => ["kanban", "report", "summary", cardId] as const,
  report: (cardId: string, commentId: string) =>
    ["kanban", "report", cardId, commentId] as const,
};
