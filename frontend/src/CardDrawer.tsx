import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, MouseEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addCardLink,
  getActivity,
  getCard,
  getReportSummary,
  queryKeys,
  removeCardLink,
  submitAccess,
  submitReport,
} from "./api";
import type { InterruptRunResponse } from "./api";
import type {
  ActiveRun,
  ActivityNode,
  BoardColumn,
  Card,
  CardComment,
  CardDetail,
  CardLabel,
  Run,
  UploadResponse,
  Workspace,
} from "./types";
import { useEscape, useNow } from "./hooks";
import { ActivityTree } from "./ActivityTree";
import { AgentGraph } from "./AgentGraph";
import { canDeleteCard } from "./cardDelete";
import { doneDisabledReason, doneTargetFor } from "./cardDone";
import { ReportPanel } from "./components/ReportPanel";
import { LabelEditor } from "./components/LabelEditor";
import { SelectMenu } from "./components/SelectMenu";
import { UploadChips } from "./components/UploadChips";
import { reportBadgeState } from "./reportBadge";
import {
  isAuditLabel,
  isImmutableLabel,
  isSyntheticLabel,
  unrepresentedLabels,
} from "./labels";
import { useAttachmentComposer } from "./useAttachmentComposer";
import { AttachmentPreview } from "./components/AttachmentPreview";
import { Transcript } from "./Transcript";
import { TranscriptPopover } from "./TranscriptPopover";
import { PREVIEW_CLOSE_DELAY_MS, isPointerNearPreview } from "./hoverIntent";
import {
  ALL_RUNS,
  countByRun,
  filterNodesForRun,
  isRootNode,
  pickVisibleSelection,
  resolveRunScope,
} from "./runScope";
import type { RunScope } from "./runScope";
import {
  buildRunBadges,
  kindLabel,
  runBadgeForNode,
  runHeadline,
  runIndexLabel,
  runMetaLabel,
  runOptionLabel,
  runStatusLabel,
  runTitle,
  subagentCountLabel,
} from "./runLabel";
import type { RunBadge } from "./runLabel";
import {
  EmptyState,
  ErrorNotice,
  LabelChip,
  SafeHtml,
  Skeleton,
  Spinner,
  StatusDot,
} from "./components/Shared";
import {
  attachmentKind,
  attachmentThumbUrl,
  approvalLinkTarget,
  canInterrupt,
  cardRef,
  commentRole,
  fmtBytes,
  fmtRelative,
  isActiveHighLevel,
  labelStyle,
  isCardLive,
  isImageAttachment,
  isModEnter,
  isNodeLive,
  isQueuedRun,
  isRunLive,
  parseTs,
  reportLinkTarget,
  resolveCardStatus,
  runTone,
  safeUrl,
  statusActivityInput,
} from "./utils";
import type { ApprovalLink, CardStatus } from "./utils";
import { dirtyHiddenCount, dirtyLabel, dirtySummaryText, dirtyTooltip } from "./workspace";

type Tab = "details" | "dependencies" | "comments" | "checks" | "files" | "agents";

type AgentView = "graph" | "tree";

const AGENT_VIEW_KEY = "kb.kanban.agentView";

const DEFAULT_TAB: Tab = "comments";

const TABS: ReadonlyArray<{ id: Tab; label: string }> = [
  { id: "comments", label: "Comments" },
  { id: "details", label: "Details" },
  { id: "dependencies", label: "Dependencies" },
  { id: "checks", label: "Checks" },
  { id: "files", label: "Files" },
  { id: "agents", label: "Agents" },
];

const AGENT_VIEWS: ReadonlyArray<{ id: AgentView; label: string }> = [
  { id: "graph", label: "Graph" },
  { id: "tree", label: "Tree" },
];

/** Stored preference, defaulting to the graph when storage is unavailable. */
function readAgentView(): AgentView {
  try {
    return window.localStorage.getItem(AGENT_VIEW_KEY) === "tree" ? "tree" : "graph";
  } catch {
    return "graph";
  }
}

interface Props {
  cardId: string;
  boardId: string | null;
  columns: BoardColumn[];
  /** Board cards, for the dependency picker in Dependencies. */
  cards: Card[];
  /** Board label catalog for the label editor in Details. */
  labels: CardLabel[];
  onLabelChange: (
    cardId: string,
    action: "add" | "remove",
    title: string,
    color?: string,
  ) => Promise<unknown>;
  labelPending: boolean;
  /** Rename/recolor a board label from Details > Labels. */
  onLabelSave: (
    labelId: string,
    patch: { title?: string; color?: string | null },
  ) => Promise<unknown>;
  /** Delete a board label from Details > Labels. */
  onLabelDelete: (labelId: string) => Promise<unknown>;
  /** Configured agent trigger label; never editable. */
  triggerLabel?: string | null;
  /** The open card's live flag from the faster board poll. */
  boardActive?: ActiveRun;
  onClose: () => void;
  onMove: (cardId: string, listId: string) => void;
  movePending: boolean;
  onComment: (cardId: string, text: string) => Promise<unknown>;
  commentPending: boolean;
  /** Deliver a message to the running turn (interrupts it when live). */
  onInterrupt: (cardId: string, text: string) => Promise<InterruptRunResponse>;
  interruptPending: boolean;
  /** Stop the running turn; the bridge moves the card to Need Action. */
  onStop: (cardId: string) => Promise<InterruptRunResponse>;
  stopPending: boolean;
  /** Clear the stored session so the next turn starts fresh. */
  onResetSession: (cardId: string) => Promise<unknown>;
  resetSessionPending: boolean;
  onUpload: (cardId: string, file: File) => Promise<UploadResponse>;
  uploadPending: boolean;
  onEdit: (
    cardId: string,
    patch: { title?: string; description?: string },
  ) => Promise<unknown>;
  editPending: boolean;
  onAudit: (cardId: string) => Promise<unknown>;
  auditPending: boolean;
  /** Ask the board page to open the delete confirmation for this card. */
  onRequestDelete: (card: Card) => void;
  notify: (text: string, error?: boolean) => void;
}

export function CardDrawer({
  cardId,
  boardId,
  columns,
  cards,
  labels,
  onLabelChange,
  labelPending,
  onLabelSave,
  onLabelDelete,
  triggerLabel,
  boardActive,
  onClose,
  onMove,
  movePending,
  onComment,
  commentPending,
  onInterrupt,
  interruptPending,
  onStop,
  stopPending,
  onResetSession,
  resetSessionPending,
  onUpload,
  uploadPending,
  onEdit,
  editPending,
  onAudit,
  auditPending,
  onRequestDelete,
  notify,
}: Props) {
  const [tab, setTab] = useState<Tab>(DEFAULT_TAB);
  const [agentView, setAgentView] = useState<AgentView>(readAgentView);
  const [graphExpanded, setGraphExpanded] = useState(false);
  // null follows the computed default; an explicit id (or ALL_RUNS) is sticky.
  const [runScopeChoice, setRunScopeChoice] = useState<RunScope | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [hovered, setHovered] = useState<{
    nodeId: string;
    anchor: DOMRect;
    bounds: DOMRect | null;
  } | null>(null);
  const [commentText, setCommentText] = useState("");
  const [reportCommentId, setReportCommentId] = useState<string | null>(null);
  const [resetConfirm, setResetConfirm] = useState(false);
  const closeRef = useRef<HTMLButtonElement>(null);
  const drawerRef = useRef<HTMLElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const closeTimerRef = useRef<number | null>(null);
  const popoverRectRef = useRef<DOMRect | null>(null);
  const insidePopoverRef = useRef(false);
  const queryClient = useQueryClient();

  // Centralized preview lifetime: a short grace period lets the pointer cross
  // the gap from a node onto the floating transcript without it vanishing.
  const cancelPreviewClose = useCallback(() => {
    if (closeTimerRef.current != null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const closePreview = useCallback(() => {
    cancelPreviewClose();
    popoverRectRef.current = null;
    insidePopoverRef.current = false;
    setHovered(null);
  }, [cancelPreviewClose]);

  const schedulePreviewClose = useCallback(() => {
    // The pointer is over the preview right now; its own leave handler owns the
    // close. Guarding here closes the ordering race between a node's leave and
    // the popover's enter.
    if (insidePopoverRef.current) return;
    // Idempotent: a far-away pointermove must not keep pushing the deadline
    // out. Only cancelPreviewClose may disarm a pending close.
    if (closeTimerRef.current != null) return;
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      popoverRectRef.current = null;
      setHovered(null);
    }, PREVIEW_CLOSE_DELAY_MS);
  }, []);

  const handlePopoverEnter = useCallback(() => {
    insidePopoverRef.current = true;
    cancelPreviewClose();
  }, [cancelPreviewClose]);

  const handlePopoverLeave = useCallback(() => {
    insidePopoverRef.current = false;
    schedulePreviewClose();
  }, [schedulePreviewClose]);

  const handlePopoverRect = useCallback((rect: DOMRect | null) => {
    popoverRectRef.current = rect;
  }, []);

  const selectAgentView = (view: AgentView) => {
    setAgentView(view);
    closePreview();
    try {
      window.localStorage.setItem(AGENT_VIEW_KEY, view);
    } catch {
      /* storage can be unavailable (private mode); the in-memory choice still works */
    }
  };

  const selectTab = (next: Tab) => {
    setTab(next);
    closePreview();
  };

  const selectNode = (nodeId: string) => {
    setSelectedNodeId(nodeId);
    closePreview();
  };

  // Hover previews are mouse-only and never appear for the pinned node. Leaving
  // a node schedules the close instead of tearing the preview down immediately,
  // so the pointer can travel onto it.
  const handleHover = (
    nodeId: string | null,
    anchor?: DOMRect | null,
    point?: { x: number; y: number } | null,
  ) => {
    if (!nodeId) {
      // Leaving a node only closes the preview once the pointer is genuinely
      // away from the node and the preview. Coordinates are missing on some
      // synthetic events, so fall back to the 200ms grace in that case.
      if (
        point &&
        hovered &&
        isPointerNearPreview(hovered.anchor, popoverRectRef.current, point)
      ) {
        // Still on/near the node or preview — keep any pending close disarmed.
        cancelPreviewClose();
        return;
      }
      schedulePreviewClose();
      return;
    }
    if (!anchor || (nodeId === selectedNodeId && !graphExpanded)) {
      closePreview();
      return;
    }
    cancelPreviewClose();
    if (hovered?.nodeId !== nodeId) popoverRectRef.current = null;
    setHovered({
      nodeId,
      anchor,
      bounds: graphExpanded ? null : (drawerRef.current?.getBoundingClientRect() ?? null),
    });
  };

  useEscape(true, onClose);

  useEffect(() => {
    closeRef.current?.focus();
    setReportCommentId(null);
    setTab(DEFAULT_TAB);
  }, [cardId]);

  const cardQuery = useQuery({
    queryKey: queryKeys.card(cardId),
    queryFn: ({ signal }) => getCard(cardId, signal),
    refetchInterval: (query) => {
      const data = query.state.data;
      // `isCardLive` covers executing kinds and the backend's queued flag; a
      // card-query run can also carry the queued marker before `active` flips.
      const live = isCardLive(data?.card.active ?? null);
      const queuedRun = (data?.runs ?? []).some(isQueuedRun);
      return live || queuedRun ? 2_000 : 15_000;
    },
    refetchIntervalInBackground: true,
  });

  const active = isActiveHighLevel(cardQuery.data?.card.active ?? null);
  const live = isCardLive(cardQuery.data?.card.active ?? null);

  // Report availability drives the drawer's "📊 Report" action and comment links.
  // Poll faster while a run is live so the saved status catches up promptly.
  const reportSummaryQuery = useQuery({
    queryKey: queryKeys.reportSummary(cardId),
    queryFn: ({ signal }) => getReportSummary(cardId, signal),
    retry: false,
    refetchInterval: () =>
      isCardLive(cardQuery.data?.card.active ?? null) ? 2_000 : 15_000,
    refetchIntervalInBackground: true,
  });
  const reportSummary = reportSummaryQuery.data?.report ?? null;
  const reportBadge = reportSummary ? reportBadgeState(live, reportSummary.status) : null;

  // A run just finished: fetch its saved report now instead of waiting for the
  // idle 15s interval, so the badge stops showing the previous status.
  const wasLive = useRef(live);
  useEffect(() => {
    if (wasLive.current && !live) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.reportSummary(cardId) });
    }
    wasLive.current = live;
  }, [live, cardId, queryClient]);

  const openReport = (commentId: string | null) => {
    const id = commentId ?? reportSummary?.comment_id ?? null;
    if (!id) {
      notify("No report available", true);
      return;
    }
    setReportCommentId(id);
  };

  const handleReportChanged = () => {
    if (reportCommentId) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.report(cardId, reportCommentId) });
    }
    void queryClient.invalidateQueries({ queryKey: queryKeys.reportSummary(cardId) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.card(cardId) });
    void queryClient.invalidateQueries({ queryKey: ["kanban", "board"] });
  };

  // Add/remove a dependency link, then refresh this card and its board tiles.
  const handleCardLink = useCallback(
    async (targetId: string, blockerId: string, action: "add" | "remove") => {
      if (action === "add") await addCardLink(targetId, blockerId);
      else await removeCardLink(targetId, blockerId);
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(targetId) });
      void queryClient.invalidateQueries({ queryKey: ["kanban", "board"] });
    },
    [queryClient],
  );

  // Approve/deny access or resume a plan straight from a comment link.
  const handleApprovalLink = async (link: ApprovalLink) => {
    try {
      if (link.kind === "access") {
        const data = await submitAccess({
          card_id: link.cardId,
          comment_id: link.commentId,
          action: link.action,
          items: link.items,
        });
        notify(
          data.flash?.trim() ||
            (link.action === "approve" ? "Access approved" : "Access denied"),
        );
      } else {
        const data = await submitReport({
          card_id: link.cardId,
          comment_id: link.commentId,
          action: "proceed",
        });
        notify(data.flash?.trim() || "Proceeding with implementation");
      }
      handleReportChanged();
    } catch (error) {
      notify(error instanceof Error ? error.message : "Approval failed", true);
    }
  };

  const activityQuery = useQuery({
    queryKey: queryKeys.activity(cardId),
    queryFn: ({ signal }) => getActivity(cardId, signal),
    enabled: tab === "agents",
    refetchInterval: (query) => {
      const data = query.state.data;
      const live =
        active ||
        !!data?.runs.some((run) => isRunLive(run)) ||
        !!data?.nodes.some((node) => isNodeLive(node));
      return live ? 2_000 : 10_000;
    },
  });

  const nodes = useMemo(() => activityQuery.data?.nodes ?? [], [activityQuery.data]);
  const runs = useMemo(() => activityQuery.data?.runs ?? [], [activityQuery.data]);
  const runCounts = useMemo(() => countByRun(nodes), [nodes]);
  const subagentTotal = useMemo(
    () => nodes.reduce((total, node) => total + (isRootNode(node) ? 0 : 1), 0),
    [nodes],
  );
  const runScope = useMemo<RunScope>(
    () => resolveRunScope(runScopeChoice, runs, nodes),
    [runScopeChoice, runs, nodes],
  );
  const runBadges = useMemo(() => buildRunBadges(runs, nodes), [runs, nodes]);

  const visibleNodes = useMemo(
    () => filterNodesForRun(nodes, runScope, runs),
    [nodes, runScope, runs],
  );
  const previewNode = visibleNodes.find((node) => node.id === hovered?.nodeId) ?? null;

  // Keep the selected node valid across polls and scope changes.
  useEffect(() => {
    if (tab !== "agents" || visibleNodes.length === 0) return;
    const next = pickVisibleSelection(visibleNodes, selectedNodeId);
    if (next !== selectedNodeId) setSelectedNodeId(next);
  }, [tab, selectedNodeId, visibleNodes]);

  // Hover previews are scoped to this card, tab, and agent view.
  useEffect(() => {
    closePreview();
  }, [cardId, tab, agentView, closePreview]);

  // The pinned node must not show a preview inline, even after auto-selection;
  // while the graph is expanded it may preview like any other node.
  useEffect(() => {
    if (!graphExpanded && hovered && hovered.nodeId === selectedNodeId) closePreview();
  }, [hovered, selectedNodeId, graphExpanded, closePreview]);

  // Opening or closing the fullscreen overlay invalidates any open preview.
  useEffect(() => {
    closePreview();
  }, [graphExpanded, closePreview]);

  // Drop the preview as soon as its node disappears from the activity payload.
  useEffect(() => {
    if (hovered && !nodes.some((node) => node.id === hovered.nodeId)) closePreview();
  }, [hovered, nodes, closePreview]);

  // Close when the hovered node is filtered out of the visible set (e.g. a poll
  // or run-scope change). Otherwise the popover unmounts without a pointerleave,
  // leaving insidePopoverRef stuck true and blocking every future close.
  useEffect(() => {
    if (hovered && !previewNode) closePreview();
  }, [hovered, previewNode, closePreview]);

  // While a preview is open, keep it alive whenever the pointer is near the
  // node or the popover itself. Scroll/resize invalidate the anchor, so the
  // preview closes right away — except for scrolling inside the preview.
  useEffect(() => {
    if (!hovered) return;
    const anchor = hovered.anchor;
    const onPointerMove = (event: PointerEvent) => {
      const point = { x: event.clientX, y: event.clientY };
      if (isPointerNearPreview(anchor, popoverRectRef.current, point)) {
        cancelPreviewClose();
      } else {
        schedulePreviewClose();
      }
    };
    const onBlur = () => closePreview();
    const onScroll = (event: Event) => {
      const target = event.target;
      if (target instanceof Element && target.closest(".kb-transcript-popover")) return;
      closePreview();
    };
    const onResize = () => closePreview();
    window.addEventListener("pointermove", onPointerMove, { passive: true });
    window.addEventListener("blur", onBlur);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("blur", onBlur);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", onResize);
    };
  }, [hovered, cancelPreviewClose, schedulePreviewClose, closePreview]);

  // Never leave a timer behind when the drawer closes.
  useEffect(
    () => () => {
      if (closeTimerRef.current != null) {
        window.clearTimeout(closeTimerRef.current);
        closeTimerRef.current = null;
      }
      popoverRectRef.current = null;
      insidePopoverRef.current = false;
    },
    [],
  );

  useEffect(() => {
    setResetConfirm(false);
    bodyRef.current?.scrollTo({ top: 0 });
  }, [tab, cardId]);

  const card = cardQuery.data?.card;
  // One resolved status for every drawer surface: the card's own flag, the
  // faster board poll, then live activity. The card query's runs carry the
  // "queued" marker before a run starts (card.active is still null then).
  // Activity runs/nodes only count while the Agents tab is open: its query is
  // disabled elsewhere, but TanStack keeps the last poll cached for minutes.
  const activity = statusActivityInput(tab, runs, nodes);
  const status = resolveCardStatus({
    card: card ?? null,
    boardActive,
    runs: [...(cardQuery.data?.runs ?? []), ...activity.runs],
    nodes: activity.nodes,
    lastRunStatus: card?.last_run_status ?? null,
  });
  const selectedNode = visibleNodes.find((node) => node.id === selectedNodeId) ?? null;
  const selectedBadge = selectedNode ? runBadgeForNode(runBadges, selectedNode) : null;
  const previewBadge = previewNode ? runBadgeForNode(runBadges, previewNode) : null;
  // Stop/Interrupt only while a turn is actually live (not queued, not idle).
  const interruptible = canInterrupt(status);
  // Deleting is refused while a turn runs or an audit is in flight; explain the
  // exact reason in the disabled button's tooltip.
  const deleteDisabledReason =
    status.kind === "audit"
      ? "Wait for the audit to finish"
      : status.tone === "live"
        ? "Stop the running turn first"
        : null;
  const wide = tab === "agents" && agentView === "graph";
  // The header's "✓ Done" shortcut: hidden when the board has no Done column or
  // the card is already there, disabled while a turn/audit/queued run owns it.
  const doneTarget = card ? doneTargetFor(columns, card) : null;
  const doneBlockedReason = doneDisabledReason(status);

  return (
    <>
      <div className="kb-drawer-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
        <aside
          ref={drawerRef}
          className={`kb-drawer${wide ? " kb-drawer-wide" : ""}`}
          role="dialog"
          aria-modal="true"
          aria-label={card?.title ?? "Card"}
        >
        <header className="kb-drawer-head">
          <div className="kb-drawer-title">
            <div className="kb-drawer-meta">
              <span className="kb-mono">#{card ? cardRef(card) : cardId}</span>
              {card ? <span>{card.list_name}</span> : null}
              {status.kind === "queued" ? (
                <span className="kb-live-pill kb-live-pill-queued" title={status.title}>
                  <StatusDot tone="queued" /> queued
                </span>
              ) : status.tone === "live" ? (
                <span className="kb-live-pill" title={status.title}>
                  <Spinner label={status.title} />
                </span>
              ) : null}
            </div>
            <h2>{card?.title ?? "Loading card…"}</h2>
          </div>
          <div className="kb-drawer-actions">
            {reportSummary && reportBadge ? (
              <button
                type="button"
                className="kb-btn kb-btn-sm kb-report-btn"
                onClick={() => openReport(reportSummary.comment_id)}
                title={reportBadge.title}
                aria-label={reportBadge.title}
              >
                <span>📊 Report</span>
                <span className="kb-report-state" data-status={reportBadge.status}>
                  {reportBadge.text}
                </span>
              </button>
            ) : null}
            {card ? (
              <AuditButton
                cardId={card.id}
                status={status}
                onAudit={onAudit}
                auditPending={auditPending}
              />
            ) : null}
            {card && interruptible ? (
              <button
                type="button"
                className="kb-btn kb-btn-sm kb-btn-danger"
                onClick={() => {
                  onStop(card.id).catch((error: unknown) => {
                    notify(error instanceof Error ? error.message : "Stop failed", true);
                  });
                }}
                disabled={stopPending || interruptPending}
                aria-label="Stop the running turn"
                title="Stop the running turn and move the card to Need Action"
              >
                ⏹ Stop
              </button>
            ) : null}
            {card?.session_id && resetConfirm ? (
              <>
                <button
                  type="button"
                  className="kb-btn kb-btn-sm kb-btn-danger"
                  onClick={() => {
                    setResetConfirm(false);
                    void onResetSession(card.id).catch(() => undefined);
                  }}
                  disabled={resetSessionPending}
                  aria-label="Confirm new session"
                  title="The next message will not remember this session's context"
                >
                  Confirm new session
                </button>
                <button
                  type="button"
                  className="kb-btn kb-btn-sm kb-btn-ghost"
                  onClick={() => setResetConfirm(false)}
                  disabled={resetSessionPending}
                >
                  Cancel
                </button>
              </>
            ) : card?.session_id ? (
              <button
                type="button"
                className="kb-btn kb-btn-sm kb-btn-ghost"
                onClick={() => setResetConfirm(true)}
                disabled={resetSessionPending}
                aria-label="Start a new session"
                title="Clear the stored session so the next message starts fresh"
              >
                New session
              </button>
            ) : null}
            {card && doneTarget && !doneTarget.alreadyDone ? (
              <button
                type="button"
                className="kb-btn kb-btn-sm kb-btn-success"
                onClick={() => onMove(card.id, doneTarget.column.id)}
                disabled={movePending || doneBlockedReason !== null}
                aria-label="Move card to Done"
                title={doneBlockedReason ?? `Move to ${doneTarget.column.name}`}
              >
                ✓ Done
              </button>
            ) : null}
            {card ? (
              <button
                type="button"
                className="kb-btn kb-btn-sm kb-btn-danger"
                onClick={() => onRequestDelete(card)}
                disabled={!canDeleteCard(status)}
                aria-label="Delete card"
                title={deleteDisabledReason ?? "Delete this card permanently"}
              >
                Delete
              </button>
            ) : null}
            <button
              type="button"
              ref={closeRef}
              className="kb-btn kb-btn-ghost"
              onClick={onClose}
              aria-label="Close card"
              title="Close (Esc)"
            >
              ✕
            </button>
          </div>
        </header>

        {card ? (
          <div className="kb-drawer-propsband">
            <CardProperties
              card={card}
              status={status}
              columns={columns}
              onMove={onMove}
              movePending={movePending}
            />
          </div>
        ) : null}

        <div className="kb-drawer-tabs" role="tablist" aria-label="Card sections">
          {TABS.map((item) => {
            const label =
              item.id === "comments"
                ? `${item.label} (${card?.comment_count ?? card?.comments?.length ?? 0})`
                : item.label;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={tab === item.id}
                className={`kb-tab${tab === item.id ? " kb-tab-active" : ""}`}
                onClick={() => selectTab(item.id)}
              >
                {label}
              </button>
            );
          })}
        </div>

        <div className="kb-drawer-body" ref={bodyRef}>
          {cardQuery.isError ? (
            <ErrorNotice error={cardQuery.error} onRetry={() => void cardQuery.refetch()} />
          ) : cardQuery.isLoading || !card ? (
            <Skeleton lines={8} />
          ) : (
            <>
              {tab === "details" ? (
                <DetailsTab
                  key={card.id}
                  card={card}
                  status={status}
                  labels={labels}
                  onLabelChange={onLabelChange}
                  labelPending={labelPending}
                  onLabelSave={onLabelSave}
                  onLabelDelete={onLabelDelete}
                  triggerLabel={triggerLabel}
                  onEdit={onEdit}
                  editPending={editPending}
                  onUpload={onUpload}
                  uploadPending={uploadPending}
                  notify={notify}
                />
              ) : null}
              {tab === "dependencies" ? (
                <DependenciesTab
                  key={card.id}
                  card={card}
                  cards={cards}
                  onLinkChange={handleCardLink}
                />
              ) : null}
              {tab === "comments" ? (
                <CommentsTab
                  cardId={cardId}
                  comments={card.comments ?? []}
                  text={commentText}
                  setText={setCommentText}
                  pending={commentPending}
                  onUpload={onUpload}
                  uploadPending={uploadPending}
                  notify={notify}
                  summaryCommentId={reportSummary?.comment_id ?? null}
                  onOpenReport={openReport}
                  onApproval={handleApprovalLink}
                  live={interruptible}
                  interruptPending={interruptPending}
                  onInterrupt={async () => {
                    const text = commentText.trim();
                    if (!text || interruptPending) return;
                    try {
                      await onInterrupt(cardId, text);
                      setCommentText("");
                    } catch (error) {
                      notify(error instanceof Error ? error.message : "Interrupt failed", true);
                    }
                  }}
                  onSubmit={async () => {
                    const text = commentText.trim();
                    if (!text || commentPending) return;
                    try {
                      await onComment(cardId, text);
                      setCommentText("");
                      notify("Comment posted — it may start a run");
                    } catch (error) {
                      notify(error instanceof Error ? error.message : "Comment failed", true);
                    }
                  }}
                />
              ) : null}
              {tab === "checks" ? <ChecksTab checklists={card.checklists ?? []} /> : null}
              {tab === "files" ? <FilesTab attachments={card.attachments ?? []} /> : null}
              {tab === "agents" ? (
                <AgentsTab
                  cardId={cardId}
                  runs={runs}
                  nodes={visibleNodes}
                  runCounts={runCounts}
                  subagentTotal={subagentTotal}
                  scope={runScope}
                  onScopeChange={setRunScopeChoice}
                  selectedNodeId={selectedNodeId}
                  onSelect={selectNode}
                  selectedNode={selectedNode}
                  selectedBadge={selectedBadge}
                  loading={activityQuery.isLoading}
                  error={activityQuery.error}
                  onRetry={() => void activityQuery.refetch()}
                  boardId={boardId}
                  view={agentView}
                  onViewChange={selectAgentView}
                  previewId={hovered?.nodeId ?? null}
                  onHover={handleHover}
                  onExpandedChange={setGraphExpanded}
                />
              ) : null}
            </>
          )}
        </div>
      </aside>
      {previewNode && hovered ? (
        <TranscriptPopover
          cardId={cardId}
          boardId={boardId}
          node={previewNode}
          anchor={hovered.anchor}
          bounds={hovered.bounds}
          onPointerEnter={handlePopoverEnter}
          onPointerLeave={handlePopoverLeave}
          onRectChange={handlePopoverRect}
          elevated={graphExpanded}
          runBadge={previewBadge}
        />
      ) : null}
      </div>
      {reportCommentId ? (
        <ReportPanel
          key={reportCommentId}
          cardId={cardId}
          commentId={reportCommentId}
          onClose={() => setReportCommentId(null)}
          onChanged={handleReportChanged}
          notify={notify}
        />
      ) : null}
    </>
  );
}

/**
 * On-demand audit trigger.
 *
 * Audits are no longer a column: the button lives in the drawer header, and
 * re-auditing is always allowed. It is disabled only while the request is in
 * flight or an audit run is already active on the card.
 */
function AuditButton({
  cardId,
  status,
  onAudit,
  auditPending,
}: {
  cardId: string;
  status: CardStatus;
  onAudit: (cardId: string) => Promise<unknown>;
  auditPending: boolean;
}) {
  const running = status.kind === "audit";
  const disabled = auditPending || running;
  const title = auditPending
    ? "Requesting an audit…"
    : running
      ? "An audit is already running"
      : "Run a read-only audit of this card and its subagents";
  return (
    <button
      type="button"
      className="kb-btn kb-btn-sm kb-audit-btn"
      onClick={() => void onAudit(cardId)}
      disabled={disabled}
      aria-label={title}
      title={title}
      data-audit-state={auditPending ? "pending" : running ? "running" : "idle"}
    >
      {auditPending ? (
        <>
          <Spinner label="Requesting audit" />
          <span>Auditing…</span>
        </>
      ) : (
        <span>🔍 Audit</span>
      )}
    </button>
  );
}

function CardProperties({
  card,
  status,
  columns,
  onMove,
  movePending,
}: {
  card: CardDetail;
  status: CardStatus;
  columns: BoardColumn[];
  onMove: (cardId: string, listId: string) => void;
  movePending: boolean;
}) {
  const workspace = card.workspace;
  const session = card.session_id ?? (card.has_session ? "attached" : null);

  return (
    <div className="kb-drawer-props" aria-label="Card properties">
      <div className="kb-prop kb-prop-list">
        <span className="kb-prop-label">List</span>
        <SelectMenu
          className="kb-prop-menu"
          align="end"
          value={card.list_id}
          disabled={movePending}
          options={columns.map((column) => ({ id: column.id, label: column.name }))}
          onChange={(id) => onMove(card.id, id)}
          ariaLabel="Move card to column"
          title="Move card to column"
        />
      </div>

      <span className="kb-prop">
        <span className="kb-prop-label">Status</span>
        <span className={`kb-prop-status kb-prop-status-${status.tone}`}>
          <StatusDot tone={status.tone} /> {status.title}
        </span>
      </span>

      <span className="kb-prop">
        <span className="kb-prop-label">Session</span>
        <span className="kb-prop-mono kb-mono" title={session ?? "No session attached"}>
          {session ?? "—"}
        </span>
      </span>

      {workspace ? (
        <>
          <span className="kb-prop">
            <span className="kb-prop-label">Branch</span>
            <span className="kb-prop-mono kb-mono" title={workspace.branch ?? undefined}>
              {workspace.branch ?? "—"}
            </span>
          </span>
          <span className="kb-prop">
            <span className="kb-prop-label">Dirty</span>
            <span
              className={
                workspace.dirty == null
                  ? "kb-prop-status-muted"
                  : workspace.dirty
                    ? "kb-prop-status-warn"
                    : "kb-prop-status-good"
              }
              title={dirtyTooltip(workspace)}
            >
              {dirtyLabel(workspace)}
            </span>
          </span>
        </>
      ) : (
        <span className="kb-prop kb-muted">No workspace attached</span>
      )}
    </div>
  );
}

/**
 * Dirty state in the Details tab: the label, the sampled changed paths and the
 * per-status counts. Paths and counts are optional extras from the backend.
 */
function DirtyDetail({ workspace }: { workspace: Workspace }) {
  const files = (workspace.dirty_files ?? []).filter(
    (path) => typeof path === "string" && path.trim() !== "",
  );
  const hidden = dirtyHiddenCount(workspace);
  const summary = dirtySummaryText(workspace);
  return (
    <>
      <span
        className={
          workspace.dirty == null
            ? "kb-prop-status-muted"
            : workspace.dirty
              ? "kb-prop-status-warn"
              : "kb-prop-status-good"
        }
        title={dirtyTooltip(workspace)}
      >
        {dirtyLabel(workspace)}
      </span>
      {files.length > 0 ? (
        <ul className="kb-dirty-list">
          {files.map((path) => (
            <li key={path} title={path}>
              {path}
            </li>
          ))}
        </ul>
      ) : null}
      {hidden > 0 ? (
        <div className="kb-muted kb-small">+{hidden} more</div>
      ) : null}
      {summary ? <div className="kb-muted kb-small">{summary}</div> : null}
    </>
  );
}

function DetailsTab({
  card,
  status,
  labels,
  onLabelChange,
  labelPending,
  onLabelSave,
  onLabelDelete,
  triggerLabel,
  onEdit,
  editPending,
  onUpload,
  uploadPending,
  notify,
}: {
  card: CardDetail;
  status: CardStatus;
  labels: CardLabel[];
  onLabelChange: (
    cardId: string,
    action: "add" | "remove",
    title: string,
    color?: string,
  ) => Promise<unknown>;
  labelPending: boolean;
  onLabelSave: (
    labelId: string,
    patch: { title?: string; color?: string | null },
  ) => Promise<unknown>;
  onLabelDelete: (labelId: string) => Promise<unknown>;
  triggerLabel?: string | null;
  onEdit: (
    cardId: string,
    patch: { title?: string; description?: string },
  ) => Promise<unknown>;
  editPending: boolean;
  onUpload: (cardId: string, file: File) => Promise<UploadResponse>;
  uploadPending: boolean;
  notify: (text: string, error?: boolean) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(card.description ?? "");
  const [editError, setEditError] = useState<string | null>(null);
  const [labelDraft, setLabelDraft] = useState("");
  const [labelError, setLabelError] = useState<string | null>(null);
  const [editingLabel, setEditingLabel] = useState<CardLabel | null>(null);
  const {
    textareaRef,
    fileInputRef,
    uploads,
    dragging,
    busy,
    onSelect,
    onPaste,
    onDragOver,
    onDragLeave,
    onDrop,
    openFilePicker,
    onFileInputChange,
  } = useAttachmentComposer({
    cardId: card.id,
    value: draft,
    setValue: setDraft,
    onUpload,
    uploadPending,
    notify,
  });

  // A drawer switch should not carry an in-flight draft onto the next card.
  useEffect(() => {
    setEditing(false);
    setDraft("");
    setEditError(null);
    setLabelDraft("");
    setLabelError(null);
    setEditingLabel(null);
  }, [card.id]);

  const cardLabels = card.labels ?? [];
  const attachedTitles = useMemo(
    () => new Set(cardLabels.map((item) => item.title.trim().toLowerCase())),
    [cardLabels],
  );
  // Merge the board catalog with the card's own labels so a label created
  // out-of-band is still editable. Bridge-owned labels are never user-editable.
  const editableLabels = useMemo(() => {
    const byTitle = new Map<string, CardLabel>();
    for (const item of [...labels, ...cardLabels]) {
      if (isSyntheticLabel(item.title) || isAuditLabel(item.title)) continue;
      const key = item.title.trim().toLowerCase();
      if (!byTitle.has(key)) byTitle.set(key, item);
    }
    return [...byTitle.values()].sort((a, b) => a.title.localeCompare(b.title));
  }, [labels, cardLabels]);
  const summaryLabels = useMemo(
    () => unrepresentedLabels(cardLabels, editableLabels),
    [cardLabels, editableLabels],
  );

  const changeLabel = async (
    action: "add" | "remove",
    title: string,
    color?: string,
  ) => {
    if (labelPending || busy) return;
    setLabelError(null);
    try {
      await onLabelChange(card.id, action, title, color);
    } catch (error) {
      setLabelError(error instanceof Error ? error.message : "Could not update labels");
    }
  };

  const submitNewLabel = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const title = labelDraft.trim();
    if (!title || labelPending || busy) return;
    setLabelDraft("");
    void changeLabel("add", title);
  };

  const beginEdit = () => {
    // Seed from the loaded card only when entering; polling must not overwrite
    // the user's draft while the textarea is open.
    setDraft(card.description ?? "");
    setEditError(null);
    setEditing(true);
  };

  const cancelEdit = () => {
    if (editPending) return;
    setEditing(false);
    setEditError(null);
  };

  const saveDescription = async () => {
    if (editPending || busy) return;
    setEditError(null);
    try {
      await onEdit(card.id, { description: draft.trim() });
      setEditing(false);
      notify("Description saved");
    } catch (error) {
      setEditError(error instanceof Error ? error.message : "Could not save description");
    }
  };

  const description = card.description ?? "";
  const hasDescription = description.trim().length > 0;

  return (
    <div className="kb-details">
      <section className="kb-description-section">
        <div className="kb-description-head">
          <h3>Description</h3>
          {!editing ? (
            <button
              type="button"
              className="kb-btn kb-btn-ghost kb-btn-sm"
              onClick={beginEdit}
              title="Edit the card description"
            >
              Edit
            </button>
          ) : null}
        </div>
        {editing ? (
          <div
            className={`kb-description-editor${dragging ? " kb-description-dragging" : ""}`}
            onDragOver={onDragOver}
            onDragLeave={onDragLeave}
            onDrop={onDrop}
          >
            <textarea
              ref={textareaRef}
              rows={8}
              maxLength={20000}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onSelect={onSelect}
              onPaste={onPaste}
              onKeyDown={(event) => {
                if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                  event.preventDefault();
                  void saveDescription();
                }
              }}
              placeholder="Describe the task (Markdown supported)…"
              aria-label="Card description"
            />
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              onChange={onFileInputChange}
            />
            <UploadChips uploads={uploads} label="Attachments uploading" />
            {editError ? (
              <div className="kb-field-error" role="alert">
                {editError}
              </div>
            ) : null}
            <div className="kb-description-actions">
              <span className="kb-description-tools">
                <button
                  type="button"
                  className="kb-btn kb-btn-ghost kb-btn-sm"
                  onClick={openFilePicker}
                  disabled={busy}
                  title="Attach files (paste or drop also works)"
                >
                  Attach
                </button>
                <span className="kb-muted kb-small">Ctrl/Cmd+Enter to save</span>
              </span>
              <button
                type="button"
                className="kb-btn kb-btn-ghost kb-btn-sm"
                onClick={cancelEdit}
                disabled={editPending || busy}
              >
                Cancel
              </button>
              <button
                type="button"
                className="kb-btn kb-btn-primary kb-btn-sm"
                onClick={() => void saveDescription()}
                disabled={editPending || busy}
              >
                {editPending ? "Saving…" : "Save"}
              </button>
            </div>
          </div>
        ) : hasDescription ? (
          <div className="kb-description-body">
            <SafeHtml html={card.body_html} text={description} />
          </div>
        ) : (
          <div className="kb-muted">No description. Click Edit to add one.</div>
        )}
      </section>

      <section>
        <h3>Labels</h3>
        {summaryLabels.length > 0 ? (
          <div className="kb-label-row">
            {summaryLabels.map((label) => (
              <LabelChip key={label.id} label={label} />
            ))}
          </div>
        ) : cardLabels.length === 0 ? (
          <p className="kb-muted">No labels on this card yet.</p>
        ) : null}
        {editableLabels.length > 0 ? (
          <>
            <div className="kb-label-editor-options" aria-label="Card labels">
              {editableLabels.map((label) => {
                const active = attachedTitles.has(label.title.trim().toLowerCase());
                return (
                  <span key={label.id} className="kb-label-chip">
                    <button
                      type="button"
                      className={`kb-label kb-label-toggle${active ? " kb-label-selected" : ""}`}
                      style={labelStyle(label.color)}
                      aria-pressed={active}
                      title={active ? `Remove ${label.title}` : `Add ${label.title}`}
                      disabled={labelPending || busy}
                      onClick={() =>
                        void changeLabel(
                          active ? "remove" : "add",
                          label.title,
                          label.color ?? undefined,
                        )
                      }
                    >
                      {label.title}
                    </button>
                    {isImmutableLabel(label.title, triggerLabel) ? null : (
                      <button
                        type="button"
                        className="kb-label-edit"
                        aria-label={`Edit ${label.title}`}
                        title={`Edit ${label.title}`}
                        disabled={labelPending || busy}
                        onClick={() => setEditingLabel(label)}
                      >
                        ✎
                      </button>
                    )}
                  </span>
                );
              })}
            </div>
            {editingLabel ? (
              <LabelEditor
                key={editingLabel.id}
                label={editingLabel}
                pending={labelPending || busy}
                onSave={onLabelSave}
                onDelete={onLabelDelete}
                onClose={() => setEditingLabel(null)}
              />
            ) : null}
          </>
        ) : null}
        <form className="kb-label-editor-new" onSubmit={submitNewLabel}>
          <input
            type="text"
            value={labelDraft}
            maxLength={128}
            placeholder="New label name"
            aria-label="New label name"
            disabled={labelPending || busy}
            onChange={(event) => setLabelDraft(event.target.value)}
          />
          <button
            type="submit"
            className="kb-btn kb-btn-ghost kb-btn-sm"
            disabled={labelPending || busy || !labelDraft.trim()}
          >
            Add
          </button>
        </form>
        {labelError ? (
          <p className="kb-error" role="alert">
            {labelError}
          </p>
        ) : null}
      </section>

      <section className="kb-facts">
        <div>
          <span className="kb-fact-label">Session</span>
          <div className="kb-fact-value kb-mono">{card.session_id ?? (card.has_session ? "attached" : "—")}</div>
        </div>
        <div>
          <span className="kb-fact-label">Status</span>
          <div className="kb-fact-value">{status.title}</div>
        </div>
      </section>

      <section>
        <h3>Workspace</h3>
        {card.workspace ? (
          <dl className="kb-workspace">
            <dt>path</dt>
            <dd className="kb-mono">{card.workspace.path ?? "—"}</dd>
            <dt>branch</dt>
            <dd className="kb-mono">{card.workspace.branch ?? "—"}</dd>
            <dt>head</dt>
            <dd className="kb-mono">{card.workspace.head ?? "—"}</dd>
            <dt>dirty</dt>
            <dd>
              <DirtyDetail workspace={card.workspace} />
            </dd>
          </dl>
        ) : (
          <div className="kb-muted">No workspace attached.</div>
        )}
      </section>
    </div>
  );
}

function DependenciesTab({
  card,
  cards,
  onLinkChange,
}: {
  card: CardDetail;
  cards: Card[];
  onLinkChange: (
    cardId: string,
    blockerId: string,
    action: "add" | "remove",
  ) => Promise<unknown>;
}) {
  const [linkError, setLinkError] = useState<string | null>(null);
  const [linkPending, setLinkPending] = useState(false);
  const blockedBy = card.blocked_by ?? [];
  const blocks = card.blocks ?? [];
  const openBlockers = blockedBy.filter((link) => !link.done).length;
  // Candidates for "add blocker": never this card, never an existing link.
  const linkedIds = new Set(
    [card.id, ...blockedBy.map((link) => link.id), ...blocks.map((link) => link.id)],
  );
  const linkOptions = [
    { id: "", label: "Add a blocker…" },
    ...cards
      .filter((item) => !linkedIds.has(item.id))
      .map((item) => ({ id: item.id, label: item.title, title: item.list_name })),
  ];

  const updateDependency = async (
    blockerId: string,
    action: "add" | "remove",
  ) => {
    if (!blockerId || linkPending) return;
    setLinkPending(true);
    setLinkError(null);
    try {
      await onLinkChange(card.id, blockerId, action);
    } catch (error) {
      setLinkError(error instanceof Error ? error.message : "Could not update dependencies");
    } finally {
      setLinkPending(false);
    }
  };

  return (
    <div className="kb-details">
      <section>
        <h3>Dependencies</h3>
        <div className="kb-deps">
          <div className="kb-deps-group">
            <span className="kb-fact-label">
              Blocked by{openBlockers > 0 ? ` · ${openBlockers} open` : ""}
            </span>
            {blockedBy.length > 0 ? (
              <ul className="kb-deps-list">
                {blockedBy.map((link) => (
                  <li key={link.id} className={`kb-dep${link.done ? " kb-dep-done" : ""}`}>
                    <span className="kb-dep-title" title={link.title}>
                      {link.title}
                    </span>
                    <span className="kb-dep-list">{link.list_name}</span>
                    <button
                      type="button"
                      className="kb-btn kb-btn-ghost kb-btn-sm"
                      aria-label={`Remove blocker ${link.title}`}
                      title="Remove this blocker"
                      disabled={linkPending}
                      onClick={() => void updateDependency(link.id, "remove")}
                    >
                      ×
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="kb-muted">Nothing is blocking this card.</p>
            )}
            <SelectMenu
              className="kb-dep-picker"
              value=""
              options={linkOptions}
              disabled={linkPending || linkOptions.length <= 1}
              onChange={(id) => void updateDependency(id, "add")}
              ariaLabel="Add a blocker"
              title="Add a card that blocks this one"
            />
          </div>
          <div className="kb-deps-group">
            <span className="kb-fact-label">Blocks</span>
            {blocks.length > 0 ? (
              <ul className="kb-deps-list">
                {blocks.map((link) => (
                  <li key={link.id} className={`kb-dep${link.done ? " kb-dep-done" : ""}`}>
                    <span className="kb-dep-title" title={link.title}>
                      {link.title}
                    </span>
                    <span className="kb-dep-list">{link.list_name}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="kb-muted">This card is not blocking anything.</p>
            )}
          </div>
          {linkError ? (
            <p className="kb-error" role="alert">
              {linkError}
            </p>
          ) : null}
        </div>
      </section>

    </div>
  );
}

/** Author initial shown in a comment avatar, or "?" when the name is missing. */
function commentInitial(author: string | null | undefined): string {
  const name = (author ?? "").trim();
  return name ? name.charAt(0).toUpperCase() : "?";
}

function CommentsTab({
  cardId,
  comments,
  text,
  setText,
  pending,
  live,
  onInterrupt,
  interruptPending,
  onSubmit,
  onUpload,
  uploadPending,
  notify,
  summaryCommentId,
  onOpenReport,
  onApproval,
}: {
  cardId: string;
  comments: CardComment[];
  text: string;
  setText: (value: string) => void;
  pending: boolean;
  /** A turn is live, so the composer's primary action interrupts it. */
  live: boolean;
  onInterrupt: () => void;
  interruptPending: boolean;
  onSubmit: () => void;
  onUpload: (cardId: string, file: File) => Promise<UploadResponse>;
  uploadPending: boolean;
  notify: (text: string, error?: boolean) => void;
  summaryCommentId: string | null;
  onOpenReport: (commentId: string | null) => void;
  onApproval: (link: ApprovalLink) => void | Promise<void>;
}) {
  // Backend keeps comments oldest → newest; the drawer reads newest first.
  const ordered = useMemo(() => [...comments].reverse(), [comments]);
  const {
    textareaRef,
    fileInputRef,
    uploads,
    dragging,
    busy,
    onSelect,
    onPaste,
    onDragOver,
    onDragLeave,
    onDrop,
    openFilePicker,
    onFileInputChange,
  } = useAttachmentComposer({
    cardId,
    value: text,
    setValue: setText,
    onUpload,
    uploadPending,
    notify,
  });

  // Report links open the native panel; access/proceed links act in place.
  const handleBodyClick = (event: MouseEvent<HTMLDivElement>) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const anchor = target.closest("a");
    if (!anchor) return;
    const href = anchor.getAttribute("href");

    const reportLink = reportLinkTarget(href);
    if (reportLink) {
      event.preventDefault();
      const commentId = reportLink.commentId ?? summaryCommentId;
      if (!commentId) {
        notify("No report available", true);
        return;
      }
      onOpenReport(commentId);
      return;
    }

    const approvalLink = approvalLinkTarget(href);
    if (!approvalLink) return;
    event.preventDefault();
    void onApproval(approvalLink);
  };

  return (
    <div className="kb-comments">
      <form
        className={`kb-composer${dragging ? " kb-composer-dragging" : ""}`}
        onSubmit={(event) => {
          event.preventDefault();
          if (busy) return;
          if (live) {
            if (!interruptPending) onInterrupt();
            return;
          }
          onSubmit();
        }}
        onDragOver={onDragOver}
        onDragLeave={onDragLeave}
        onDrop={onDrop}
      >
        <textarea
          ref={textareaRef}
          value={text}
          rows={3}
          maxLength={20000}
          onChange={(e) => setText(e.target.value)}
          onPaste={onPaste}
          onSelect={onSelect}
          onKeyDown={(event) => {
            if (!isModEnter(event)) return;
            event.preventDefault();
            if (busy || pending || interruptPending || !text.trim()) return;
            event.currentTarget.form?.requestSubmit();
          }}
          placeholder={
            live
              ? "Message the running turn — Interrupt & send takes over the current turn…"
              : "Post a comment as you — this can trigger a run…"
          }
          aria-label="New comment"
        />
        <input
          ref={fileInputRef}
          type="file"
          multiple
          hidden
          onChange={onFileInputChange}
        />
        <UploadChips uploads={uploads} label="Attachments uploading" />
        <div className="kb-composer-actions">
          <span className="kb-composer-tools">
            <button
              type="button"
              className="kb-btn kb-btn-ghost kb-btn-sm"
              onClick={openFilePicker}
              disabled={busy}
              title="Attach files (paste or drop also works)"
            >
              Attach
            </button>
            <span className="kb-muted">Posting as you</span>
            <span className="kb-muted kb-small">Ctrl/Cmd+Enter to send</span>
          </span>
          <span className="kb-composer-submit">
            {live ? (
              <button
                type="button"
                className="kb-btn kb-btn-ghost"
                onClick={onSubmit}
                disabled={pending || interruptPending || busy || !text.trim()}
                title="Post a comment without taking over the running turn"
              >
                {pending ? "Posting…" : "Comment"}
              </button>
            ) : null}
            <button
              type="submit"
              className={live ? "kb-btn kb-btn-danger" : "kb-btn kb-btn-primary"}
              disabled={pending || interruptPending || busy || !text.trim()}
              title={
                live ? "Interrupt the running turn and deliver this message" : "Post a comment"
              }
            >
              {live
                ? interruptPending
                  ? "Interrupting…"
                  : "⏹ Interrupt & send"
                : pending
                  ? "Posting…"
                  : "Comment"}
            </button>
          </span>
        </div>
      </form>

      {ordered.length === 0 ? (
        <EmptyState>No comments yet.</EmptyState>
      ) : (
        <ul className="kb-comment-list">
          {ordered.map((comment) => {
            const { isSelf, isAgent, label } = commentRole(comment);
            const variant = isAgent ? "agent" : isSelf ? "self" : "other";
            const createdMs = parseTs(comment.created_at);
            return (
              <li key={comment.id} className={`kb-comment kb-comment--${variant}`}>
                <span className="kb-comment-avatar" aria-hidden="true">
                  {isAgent ? "🤖" : commentInitial(comment.author)}
                </span>
                <div className="kb-comment-bubble">
                  <div className="kb-comment-head">
                    <span className="kb-comment-author">{comment.author ?? "Unknown"}</span>
                    <span className="kb-comment-role">{label}</span>
                    {createdMs != null ? (
                      <time
                        className="kb-comment-time"
                        dateTime={comment.created_at ?? undefined}
                        title={new Date(createdMs).toLocaleString()}
                      >
                        {fmtRelative(comment.created_at)}
                      </time>
                    ) : null}
                  </div>
                  <div className="kb-comment-body" onClick={handleBodyClick}>
                    <SafeHtml html={comment.body_html} text={comment.body_text} />
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function ChecksTab({ checklists }: { checklists: import("./types").Checklist[] }) {
  if (checklists.length === 0) return <EmptyState>No checklists yet.</EmptyState>;
  return (
    <div className="kb-checks">
      {checklists.map((checklist, index) => {
        const done = checklist.items.filter((item) => item.done).length;
        return (
          <section key={`${checklist.name}-${index}`} className="kb-checklist">
            <h3>
              {checklist.name} <span className="kb-muted">{done}/{checklist.items.length}</span>
            </h3>
            <ul>
              {checklist.items.map((item) => (
                <li key={item.id} className={item.done ? "kb-check-done" : ""}>
                  <span className="kb-check-box" aria-hidden="true">{item.done ? "✓" : ""}</span>
                  <span>{item.text}</span>
                  <span className="kb-sr-only">{item.done ? "completed" : "not completed"}</span>
                </li>
              ))}
            </ul>
          </section>
        );
      })}
    </div>
  );
}

function AttachmentThumb({ name, src }: { name: string; src: string }) {
  const [failed, setFailed] = useState(false);
  if (failed) return null;
  return (
    <a
      className="kb-file-thumb"
      href={src}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={`Open ${name}`}
    >
      <img src={src} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
    </a>
  );
}

function FilesTab({ attachments }: { attachments: import("./types").Attachment[] }) {
  if (attachments.length === 0) return <EmptyState>No attachments.</EmptyState>;
  return (
    <ul className="kb-files">
      {attachments.map((file) => (
        <FileRow key={file.id} file={file} />
      ))}
    </ul>
  );
}

/**
 * One Files-tab row. Images show a thumbnail; anything else the board can
 * render (PDF, video, audio, HTML, text) gets a Preview toggle that opens it
 * in place instead of sending you to a download page.
 */
function FileRow({ file }: { file: import("./types").Attachment }) {
  const [open, setOpen] = useState(false);
  const href = safeUrl(file.url);
  const kind = attachmentKind(file);
  const thumbUrl = kind === "image" && isImageAttachment(file) ? attachmentThumbUrl(file.url) : null;
  const previewable = Boolean(href) && kind !== "file" && !thumbUrl;
  return (
    <li className="kb-file-row">
      <div className="kb-file-line">
        {thumbUrl ? <AttachmentThumb name={file.name} src={thumbUrl} /> : null}
        <span className="kb-file-name">
          {href ? (
            <a href={href} target="_blank" rel="noopener noreferrer">
              {file.name}
            </a>
          ) : (
            file.name
          )}
        </span>
        {kind !== "file" ? <span className="kb-badge">{kind}</span> : null}
        {(file.size_bytes ?? 0) > 0 ? (
          <span className="kb-muted">{fmtBytes(file.size_bytes)}</span>
        ) : null}
        {previewable ? (
          <button
            type="button"
            className="kb-btn kb-btn-ghost kb-btn-sm"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
          >
            {open ? "Hide" : "Preview"}
          </button>
        ) : null}
      </div>
      {open && previewable ? <AttachmentPreview file={file} /> : null}
    </li>
  );
}

function AgentsTab({
  cardId,
  runs,
  nodes,
  runCounts,
  subagentTotal,
  scope,
  onScopeChange,
  selectedNodeId,
  selectedNode,
  selectedBadge,
  onSelect,
  loading,
  error,
  onRetry,
  boardId,
  view,
  onViewChange,
  previewId,
  onHover,
  onExpandedChange,
}: {
  cardId: string;
  runs: Run[];
  nodes: ActivityNode[];
  runCounts: Record<string, number>;
  subagentTotal: number;
  scope: RunScope;
  onScopeChange: (scope: RunScope) => void;
  selectedNodeId: string | null;
  selectedNode: ActivityNode | null;
  selectedBadge: RunBadge | null;
  onSelect: (nodeId: string) => void;
  loading: boolean;
  error: unknown;
  onRetry: () => void;
  boardId: string | null;
  view: AgentView;
  onViewChange: (view: AgentView) => void;
  previewId: string | null;
  onHover: (
    nodeId: string | null,
    anchor?: DOMRect | null,
    point?: { x: number; y: number } | null,
  ) => void;
  onExpandedChange: (expanded: boolean) => void;
}) {
  const now = useNow(
    nodes.some((node) => isNodeLive(node)) || runs.some((run) => isRunLive(run)),
  );
  const selectedCount = runCounts[scope] ?? 0;
  const runRows = useMemo(
    () =>
      runs.map((run) => {
        const count = runCounts[run.run_id] ?? 0;
        const live = isRunLive(run);
        const clock = live ? now : undefined;
        return {
          run,
          count,
          option: runOptionLabel(run),
          title: runTitle(run, count, clock),
          label: runHeadline(run),
          kind: kindLabel(run.kind),
          index: runIndexLabel(run),
          meta: runMetaLabel(run, count, clock),
        };
      }),
    [runs, runCounts, now],
  );

  return (
    <div className="kb-activity">
      <section>
        <h3>Runs</h3>
        {runRows.length === 0 ? (
          <EmptyState>No runs recorded for this card.</EmptyState>
        ) : (
          <ul className="kb-run-list">
            {runRows.map(({ run, label, kind, index, meta, title }) => {
              const opaqueId = run.session_id ?? run.run_id;
              return (
                <li key={run.run_id} className="kb-run" title={title}>
                  <StatusDot tone={runTone(run)} />
                  <div className="kb-run-main">
                    <div className="kb-run-head">
                      <span className="kb-run-kind">{kind}</span>
                      {index ? <span className="kb-run-index kb-mono">{index}</span> : null}
                      <strong className="kb-run-status">{runStatusLabel(run)}</strong>
                      <span className="kb-muted">· {run.agent ?? "agent"}</span>
                    </div>
                    <div className="kb-run-label" title={opaqueId}>
                      {label}
                    </div>
                    <div className="kb-run-meta kb-muted kb-small">{meta}</div>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <section className="kb-activity-body">
        <div className="kb-agents-head">
          <h3>Agents</h3>
          <div className="kb-agents-controls">
            {runs.length > 0 ? (
              <div className="kb-run-scope">
                <span className="kb-run-scope-label">Run</span>
                <SelectMenu
                  className="kb-run-scope-select"
                  align="end"
                  value={scope}
                  onChange={onScopeChange}
                  ariaLabel="Run"
                  options={[
                    { id: ALL_RUNS, label: `All runs · ${subagentCountLabel(subagentTotal)}` },
                    ...runRows.map(({ run, option, title }) => ({
                      id: run.run_id,
                      label: option,
                      title,
                    })),
                  ]}
                />
              </div>
            ) : null}
            <div className="kb-view-toggle" role="group" aria-label="Agent view">
              {AGENT_VIEWS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`kb-view-toggle-btn${view === item.id ? " kb-view-toggle-btn-active" : ""}`}
                  aria-pressed={view === item.id}
                  onClick={() => onViewChange(item.id)}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </div>
        </div>
        {error ? (
          <ErrorNotice error={error} onRetry={onRetry} />
        ) : loading ? (
          <Skeleton lines={6} />
        ) : (
          <>
            {scope !== ALL_RUNS && selectedCount === 0 ? (
              <div className="kb-run-scope-empty" role="status">
                No subagents in this run yet — switch to All runs.
              </div>
            ) : null}
            <div className="kb-activity-split">
              {view === "graph" ? (
                <AgentGraph
                  nodes={nodes}
                  selectedId={selectedNodeId}
                  onSelect={onSelect}
                  now={now}
                  previewId={previewId}
                  onHover={onHover}
                  onExpandedChange={onExpandedChange}
                  runs={runs}
                  scope={scope}
                  onScopeChange={onScopeChange}
                />
              ) : (
                <ActivityTree
                  nodes={nodes}
                  selectedId={selectedNodeId}
                  onSelect={onSelect}
                  now={now}
                  previewId={previewId}
                  onHover={onHover}
                  runs={runs}
                  scope={scope}
                />
              )}
              <Transcript
                cardId={cardId}
                node={selectedNode}
                boardId={boardId}
                runBadge={selectedBadge}
              />
            </div>
          </>

        )}
      </section>
    </div>
  );
}
