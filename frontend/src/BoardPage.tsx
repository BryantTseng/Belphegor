import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { MutableRefObject } from "react";
import {
  DndContext,
  DragOverlay,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import type { DragEndEvent, DragOverEvent, DragStartEvent } from "@dnd-kit/core";
import { sortableKeyboardCoordinates } from "@dnd-kit/sortable";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addCardLabel,
  addComment,
  ApiError,
  createCard,
  deleteBoardLabel,
  deleteCard,
  editBoardLabel,
  getBoard,
  getBoards,
  interruptRun,
  moveCard,
  queryKeys,
  removeCardLabel,
  requestAudit,
  resetSession,
  stopRun,
  updateCard,
  uploadAttachment,
} from "./api";
import type { BoardData, BoardViewMode, Card, CardResponse } from "./types";
import { BoardColumn } from "./components/BoardColumn";
import { CardTileView } from "./components/CardTile";
import { CommandPalette } from "./components/CommandPalette";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { ListView } from "./components/ListView";
import { NewCardModal } from "./components/NewCardModal";
import { SelectionBar } from "./components/SelectionBar";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { EmptyState, ErrorNotice, Skeleton } from "./components/Shared";
import { UpdateBanner } from "./components/UpdateBanner";
import { CardDrawer } from "./CardDrawer";
import { deleteCardPrompt } from "./cardDelete";
import { nextBuildState } from "./buildWatch";
import {
  isDoneColumn,
  normalizeOverrides,
  pruneOverrides,
  readOverrides,
  setColumnOverrides,
  toggleCardOverride,
  writeOverrides,
  type CollapseOverrides,
} from "./cardCollapse";
import {
  extendSelection,
  pruneSelection,
  toggleSelection,
} from "./cardSelection";
import {
  COLUMN_DROP_PREFIX,
  moveCardInList,
  planDrop,
  previewDropTarget,
  resolveDropTarget,
} from "./dragMove";
import type { DropPreview } from "./dragMove";
import { boardCollisionDetection } from "./dragCollision";
import { isSyntheticLabel, selectableLabels } from "./labels";
import type { SelectedLabelPayload } from "./labels";
import {
  markSeen,
  readSeen,
  reconcileSeen,
  writeSeen,
} from "./needActionSeen";
import { useBoardPan, useColorScheme, useHashCardId, useNeedActionAlert } from "./hooks";
import { playNeedActionChime } from "./sound";
import {
  buildNeedsByBoard,
  buildOpenByBoard,
  cardRef,
  compareCardsByPosition,
  insertMarkdownAt,
  interruptToast,
  isActiveHighLevel,
  isNeedsActionColumn,
  readBoardPref,
  readSoundPref,
  setCardHash,
  uploadMarkdown,
  writeBoardPref,
  writeSoundPref,
} from "./utils";

function boardHasActive(board: BoardData | undefined): boolean {
  return !!board?.cards.some((card) => isActiveHighLevel(card.active ?? null));
}

/**
 * Fast polling also covers queued cards: they will start (and change columns)
 * as soon as a run slot frees, so a 15s idle poll would miss the transition.
 * `isActiveHighLevel` stays running-only, so the live dot ignores queued
 * cards; only the poll cadence and card/list/drawer surfaces react.
 */
function boardNeedsFastPoll(board: BoardData | undefined): boolean {
  return !!board?.cards.some(
    (card) =>
      card.active === "queued" ||
      isActiveHighLevel(card.active ?? null),
  );
}

const DISMISSED_BUILD_KEY = "kb.build.dismissed";

function readDismissedBuild(): string | null {
  try {
    return window.sessionStorage.getItem(DISMISSED_BUILD_KEY);
  } catch {
    return null;
  }
}

function writeDismissedBuild(id: string): void {
  try {
    window.sessionStorage.setItem(DISMISSED_BUILD_KEY, id);
  } catch {
    // Storage can be unavailable (private mode, disabled cookies); the
    // dismissal then only lasts for this page instance.
  }
}

interface MoveCardVars {
  cardId: string;
  listId: string;
  /** Final sort key computed by the drag layer; omitted by ListView/CardDrawer. */
  position?: number;
  /** Pre-drag cache snapshot; present only for drag-and-drop moves. */
  snapshot?: BoardData | null;
}

function LoadingColumns({ count, lines }: { count: number; lines: number }) {
  return (
    <div className="kb-columns">
      {Array.from({ length: count }, (_, index) => (
        <div className="kb-column" key={index}>
          <Skeleton lines={lines} />
        </div>
      ))}
    </div>
  );
}

export function BoardPage() {
  const queryClient = useQueryClient();
  // Subscribe to theme toggles so inline label-chip colors recompute.
  useColorScheme();
  const hashCardId = useHashCardId();
  const { onPointerDown: onBoardPointerDown, panning } = useBoardPan();
  const [boardId, setBoardId] = useState<string | null>(() => readBoardPref());
  const [labelFilter, setLabelFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [viewMode, setViewMode] = useState<BoardViewMode>("board");
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [activeDragCard, setActiveDragCard] = useState<Card | null>(null);
  const [overListId, setOverListId] = useState<string | null>(null);
  const [dropPreview, setDropPreview] = useState<DropPreview | null>(null);
  const [dragBusy, setDragBusy] = useState(false);
  const dragSnapshotRef: MutableRefObject<BoardData | null> = useRef<BoardData | null>(null);
  const [newCard, setNewCard] = useState<{ open: boolean; listId?: string }>({ open: false });
  const [newCardError, setNewCardError] = useState<unknown>(null);
  const [deleteTarget, setDeleteTarget] = useState<Card | null>(null);
  // Multi-select state; the anchor is the last clicked card, used for ranges.
  const [selectedIds, setSelectedIds] = useState<ReadonlySet<string>>(() => new Set());
  const selectedAnchorRef = useRef<string | null>(null);
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false);
  const [createUploading, setCreateUploading] = useState(false);
  const [toast, setToast] = useState<{ text: string; error?: boolean } | null>(null);
  // Manual refresh only: never derived from isFetching, so background polling
  // cannot make the button dim or spin on its own.
  const [refreshing, setRefreshing] = useState(false);
  const [soundOn, setSoundOn] = useState(readSoundPref);
  // Per-card collapse overrides, namespaced by board id in localStorage. Done
  // cards default to collapsed; only explicit disagreements are stored.
  const [collapseOverrides, setCollapseOverrides] = useState<CollapseOverrides>(() =>
    boardId ? readOverrides(boardId) : {},
  );
  // Per-card "seen in needs-action" ids, namespaced by board id in
  // localStorage. Unseen cards in needs-action columns blink until opened.
  const [seenState, setSeenState] = useState<{
    boardId: string | null;
    seen: ReadonlySet<string>;
  }>(() => ({
    boardId: boardId ?? null,
    seen: boardId ? readSeen(boardId) : new Set(),
  }));
  // Build identity: the first id this tab sees is the bundle it loaded. A newer
  // incoming id flags the tab stale and is kept until a reload (never re-adopt).
  const seenBuildRef = useRef<string>("");
  const autoReloadedRef = useRef(false);
  const [staleBuildId, setStaleBuildId] = useState<string | null>(null);
  const [dismissedBuildId, setDismissedBuildId] = useState<string | null>(readDismissedBuild);

  const notify = (text: string, error = false) => {
    setToast({ text, error });
    window.setTimeout(() => setToast(null), 3200);
  };

  const toggleSound = () => {
    const next = !soundOn;
    setSoundOn(next);
    writeSoundPref(next);
    if (next) playNeedActionChime();
  };

  const boardsQuery = useQuery({
    queryKey: queryKeys.boards,
    queryFn: ({ signal }) => getBoards(signal),
    staleTime: 30_000,
  });

  const loadedBoards = boardsQuery.data?.boards;

  // A persisted id can point at a board that was deleted/renamed. Never let it
  // drive a board query (and a 404 error screen): fall back to the first board.
  const effectiveBoardId = useMemo(() => {
    const boards = loadedBoards ?? [];
    if (boards.length === 0) return null;
    if (boardId && boards.some((summary) => summary.id === boardId)) return boardId;
    return boards[0].id;
  }, [boardId, loadedBoards]);

  useEffect(() => {
    if (!effectiveBoardId || boardId === effectiveBoardId) return;
    setBoardId(effectiveBoardId);
    writeBoardPref(effectiveBoardId);
  }, [effectiveBoardId, boardId]);

  // Overrides are per board, so re-read them whenever the active board changes
  // (including the persisted id falling back to the first available board).
  useEffect(() => {
    if (!effectiveBoardId) return;
    setCollapseOverrides(readOverrides(effectiveBoardId));
  }, [effectiveBoardId]);

  // Seen ids are per board, so re-read them whenever the active board changes.
  useEffect(() => {
    if (!effectiveBoardId) return;
    setSeenState((prev) =>
      prev.boardId === effectiveBoardId
        ? prev
        : { boardId: effectiveBoardId, seen: readSeen(effectiveBoardId) },
    );
  }, [effectiveBoardId]);

  const needsSeen = useMemo(() => {
    if (!effectiveBoardId) return new Set<string>();
    if (seenState.boardId === effectiveBoardId) return seenState.seen;
    return readSeen(effectiveBoardId);
  }, [effectiveBoardId, seenState]);

  // Persist seen ids on every change (including reconciliation) for their board.
  useEffect(() => {
    if (!seenState.boardId) return;
    writeSeen(seenState.boardId, seenState.seen);
  }, [seenState]);

  const boardQuery = useQuery({
    queryKey: queryKeys.board(effectiveBoardId ?? ""),
    queryFn: ({ signal }) => getBoard(effectiveBoardId ?? "", signal),
    enabled: !!effectiveBoardId,
    refetchInterval: (query) => {
      // A drag (or its drop settling) owns the cache: polling now would race
      // the optimistic placement and make the card visibly jump.
      if (dragBusy) return false;
      return boardNeedsFastPoll(query.state.data) ? 2_000 : 15_000;
    },
    refetchIntervalInBackground: true,
  });

  const handleRefresh = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      await Promise.allSettled([
        boardsQuery.refetch(),
        effectiveBoardId ? boardQuery.refetch() : Promise.resolve(),
      ]);
    } finally {
      setRefreshing(false);
    }
  };

  // A long-lived tab keeps its loaded bundle until it reloads, even after the
  // bridge rebuilds. Treat the first build id this tab sees as its own; a later
  // different id means the served JS changed underneath it. Only successful
  // board responses are trusted (an error is not evidence of a new build).
  useEffect(() => {
    if (boardQuery.isError || !boardQuery.data) return;
    const incoming = boardQuery.data.build_id?.trim() || undefined;
    const next = nextBuildState(seenBuildRef.current, incoming);
    seenBuildRef.current = next.seen;
    if (!incoming) return; // No id in this response: nothing to compare.
    if (next.stale) {
      setStaleBuildId(incoming);
    } else {
      // Same id as the loaded bundle again (e.g. a rolled-back build): the
      // notice no longer applies.
      setStaleBuildId(null);
    }
  }, [boardQuery.data, boardQuery.isError]);

  // Reload a stale tab on its own only while it is hidden and nothing would be
  // lost: an open drawer or an in-flight drag keeps the old page until the user
  // returns. A visible tab only ever shows the banner. The guard makes the
  // reload one-shot (and survives StrictMode's double effect run).
  useEffect(() => {
    if (!staleBuildId) return;

    const reloadIfSafe = () => {
      if (autoReloadedRef.current) return;
      if (document.visibilityState !== "hidden") return;
      if (hashCardId || dragBusy) return;
      autoReloadedRef.current = true;
      window.location.reload();
    };

    reloadIfSafe();
    document.addEventListener("visibilitychange", reloadIfSafe);
    return () => document.removeEventListener("visibilitychange", reloadIfSafe);
  }, [staleBuildId, hashCardId, dragBusy]);

  // Sidebar liveness: each non-active board gets a light poll so its live dot
  // is honest. The current board is already covered by boardQuery (2s/15s).
  const livenessQueries = useQueries({
    queries: (loadedBoards ?? [])
      .filter((summary) => summary.id !== effectiveBoardId)
      .map((summary) => ({
        queryKey: queryKeys.board(summary.id),
        queryFn: ({ signal }: { signal: AbortSignal }) => getBoard(summary.id, signal),
        staleTime: 30_000,
        refetchInterval: 30_000,
        refetchIntervalInBackground: true,
      })),
  });

  const board = boardQuery.data;

  const markCardSeen = useCallback(
    (cardId: string) => {
      if (!effectiveBoardId) return;
      setSeenState((prev) => {
        const current = prev.boardId === effectiveBoardId ? prev.seen : readSeen(effectiveBoardId);
        if (prev.boardId === effectiveBoardId && current.has(cardId)) return prev;
        return { boardId: effectiveBoardId, seen: markSeen(current, cardId) };
      });
    },
    [effectiveBoardId],
  );

  // Reconcile seen entries with current needs-action membership: cards that
  // left every needs-action column (or were deleted) drop out and re-arm.
  useEffect(() => {
    if (!effectiveBoardId || !board || board.id !== effectiveBoardId) return;
    if (seenState.boardId !== effectiveBoardId) return;
    const next = reconcileSeen(seenState.seen, board.cards);
    if (next.size === seenState.seen.size) return;
    setSeenState({ boardId: effectiveBoardId, seen: next });
  }, [effectiveBoardId, board, seenState]);

  // Opening a card (tile, list, palette or deep link) — or having its drawer
  // already open when it lands in a needs-action column — marks it seen.
  useEffect(() => {
    if (!hashCardId || !board) return;
    const openCard = board.cards.find((card) => card.id === hashCardId);
    if (!openCard || !isNeedsActionColumn(openCard.list_name)) return;
    markCardSeen(hashCardId);
  }, [hashCardId, board, markCardSeen]);

  /**
   * Apply a collapse update: drop overrides for cards the board no longer has
   * (deleted/moved away cards would otherwise keep orphaned entries forever),
   * then persist the pruned map for the active board.
   */
  const commitCollapse = (next: CollapseOverrides) => {
    const cards = board?.cards ?? [];
    const doneByList = new Map(
      (board?.columns ?? []).map((column) => [column.id, isDoneColumn(column)] as const),
    );
    // Column-wide actions would otherwise pin the current default on every card
    // (collapsing a Done column stores true×N), leaving a moved card stuck. Keep
    // only genuine disagreements, then drop ids the board no longer has.
    const normalized = normalizeOverrides(
      next,
      cards.map((card) => ({
        id: card.id,
        doneColumn: doneByList.get(card.list_id) ?? false,
      })),
    );
    const pruned = pruneOverrides(
      normalized,
      cards.map((card) => card.id),
    );
    setCollapseOverrides(pruned);
    if (effectiveBoardId) writeOverrides(effectiveBoardId, pruned);
  };

  // The open drawer card's live flag from the faster board poll; the card
  // query alone can lag a queued/planning run by up to its idle interval.
  const drawerBoardActive = hashCardId
    ? (board?.cards.find((card) => card.id === hashCardId)?.active ?? null)
    : null;

  // Snapshot the current board plus every sidebar board already loaded so a
  // needs-action arrival on any of them can ring.
  const alertBoards = useMemo(() => {
    const list: Array<{ id: string; cards: ReadonlyArray<Card> }> = [];
    if (board) list.push({ id: board.id, cards: board.cards });
    for (const query of livenessQueries) {
      if (query.data) list.push({ id: query.data.id, cards: query.data.cards });
    }
    return list;
  }, [board, livenessQueries]);

  const { suppress } = useNeedActionAlert({
    boards: alertBoards,
    enabled: soundOn,
    pausedBoardId: dragBusy ? effectiveBoardId : null,
  });

  const liveBoardIds = useMemo(() => {
    const ids = new Set<string>();
    if (effectiveBoardId && boardHasActive(board)) ids.add(effectiveBoardId);
    for (const query of livenessQueries) {
      if (query.data && boardHasActive(query.data)) ids.add(query.data.id);
    }
    return ids;
  }, [board, effectiveBoardId, livenessQueries]);

  const needsByBoard = useMemo(
    () => buildNeedsByBoard([board, ...livenessQueries.map((query) => query.data)]),
    [board, livenessQueries],
  );

  const openByBoard = useMemo(
    () => buildOpenByBoard([board, ...livenessQueries.map((query) => query.data)]),
    [board, livenessQueries],
  );

  const selectBoard = (id: string) => {
    if (id !== effectiveBoardId) setCardHash(null);
    setBoardId(id);
    writeBoardPref(id);
    setSidebarOpen(false);
    setPaletteOpen(false);
  };

  const moveMutation = useMutation({
    mutationFn: ({ cardId, listId, position }: MoveCardVars) => moveCard(cardId, listId, position),
    onMutate: async (vars) => {
      if (!effectiveBoardId) return { previous: undefined };
      const key = queryKeys.board(effectiveBoardId);
      // Never revert: the drag layer already placed the preview, and reverting
      // here would snap it back before the mutation finishes.
      await queryClient.cancelQueries({ queryKey: key }, { revert: false });
      // Drag moves already placed the card in its final slot synchronously (so
      // the overlay animation has a target); treat the drag-start snapshot as
      // `previous` and leave the cache alone. Legacy callers still get the
      // optimistic list_id/list_name mapping here.
      const previous = vars.snapshot ?? queryClient.getQueryData<BoardData>(key);
      if (!vars.snapshot && previous) {
        const targetName = previous.columns.find((column) => column.id === vars.listId)?.name;
        queryClient.setQueryData<BoardData>(key, {
          ...previous,
          cards: previous.cards.map((card) =>
            card.id === vars.cardId
              ? {
                  ...card,
                  list_id: vars.listId,
                  list_name: targetName ?? card.list_name,
                  ...(vars.position !== undefined ? { position: vars.position } : {}),
                }
              : card,
          ),
        });
      }
      return { previous };
    },
    onError: (error, vars, context) => {
      // A newer drag owns the cache now; restoring an older snapshot here would
      // wipe its live preview.
      const newerDragActive =
        dragSnapshotRef.current !== null &&
        dragSnapshotRef.current !== (vars.snapshot ?? null);
      if (effectiveBoardId && context?.previous && !newerDragActive) {
        queryClient.setQueryData(queryKeys.board(effectiveBoardId), context.previous);
      }
      notify(error instanceof Error ? error.message : "Move failed", true);
    },
    onSettled: (_data, _error, vars) => {
      // Skip the board refetch while a newer drag is in flight so a previous
      // mutation settling cannot overwrite the live preview.
      const newerDragActive =
        dragSnapshotRef.current !== null &&
        dragSnapshotRef.current !== (vars.snapshot ?? null);
      if (effectiveBoardId && !newerDragActive) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.cardId) });
      // Only release the drag state this mutation owned; a newer drag may have
      // replaced the snapshot while this one was in flight.
      if (dragSnapshotRef.current === (vars.snapshot ?? null)) {
        dragSnapshotRef.current = null;
        setDragBusy(false);
      }
    },
  });

  const createMutation = useMutation({
    mutationFn: createCard,
    onSuccess: (response) => {
      setNewCard({ open: false });
      setNewCardError(null);
      if (isNeedsActionColumn(response.card.list_name)) suppress(response.card.id);
      if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      notify("Card created");
      setCardHash(response.card.id);
    },
    onError: (error) => setNewCardError(error),
  });

  // Drawer mutations live in the drawer, but comments/creates can start runs:
  // invalidating the board keeps active spinners and polling honest.
  const commentMutation = useMutation({
    mutationFn: ({ cardId, text }: { cardId: string; text: string }) => addComment(cardId, text),
    onSuccess: (_data, vars) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.cardId) });
      void queryClient.invalidateQueries({ queryKey: queryKeys.activity(vars.cardId) });
      if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
    },
  });

  // Interrupt/Stop mutate the live turn, so the drawer, the run activity and the
  // board spinners all need the same refresh the comment path does. The toast
  // copy comes from the delivery reported by the bridge.
  const refreshAfterInterrupt = (cardId: string) => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.card(cardId) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.activity(cardId) });
    if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
  };

  const interruptMutation = useMutation({
    mutationFn: ({ cardId, text }: { cardId: string; text: string }) =>
      interruptRun(cardId, text),
    onSuccess: (data, vars) => {
      refreshAfterInterrupt(vars.cardId);
      notify(interruptToast(data.delivery));
    },
  });

  const stopMutation = useMutation({
    mutationFn: (cardId: string) => stopRun(cardId),
    onSuccess: (data, cardId) => {
      refreshAfterInterrupt(cardId);
      // The user ended the run, so the card landing in Need Action is expected:
      // do not ring the needs-action alert for it.
      suppress(cardId);
      notify(interruptToast(data.delivery));
    },
  });

  /**
   * Drop every cached trace of one card. `finishDelete` (single-card) and the
   * bulk delete loop share this; an already-absent card (404) ends in exactly
   * the same state.
   */
  const purgeCardCache = (cardId: string) => {
    queryClient.removeQueries({ queryKey: queryKeys.card(cardId) });
    queryClient.removeQueries({ queryKey: queryKeys.activity(cardId) });
    queryClient.removeQueries({ queryKey: queryKeys.reportSummary(cardId) });
    // Report payloads are keyed ["kanban", "report", cardId, commentId]; the
    // summary key occupies its own slot, so this predicate only hits details.
    queryClient.removeQueries({
      predicate: (query) =>
        query.queryKey.length >= 3 &&
        query.queryKey[0] === "kanban" &&
        query.queryKey[1] === "report" &&
        query.queryKey[2] === cardId,
    });
  };

  /** Shared single-card delete cleanup: caches, board, toast and dialog. */
  const finishDelete = (cardId: string) => {
    suppress(cardId);
    purgeCardCache(cardId);
    if (effectiveBoardId) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
    }
    void queryClient.invalidateQueries({ queryKey: queryKeys.boards });
    setCardHash(null);
    notify("Card deleted");
    setDeleteTarget(null);
  };

  const resetSessionMutation = useMutation({
    mutationFn: (cardId: string) => resetSession(cardId),
    onSuccess: (_data, cardId) => {
      refreshAfterInterrupt(cardId);
      notify("Session reset; the next message starts a fresh session");
    },
    onError: (error) => {
      notify(error instanceof Error ? error.message : "Reset session failed", true);
    },
  });

  const deleteMutation = useMutation({
    mutationFn: deleteCard,
    onSuccess: (_data, cardId) => finishDelete(cardId),
    onError: (error, cardId) => {
      // A card that is already gone is a success from the user's point of view.
      if (error instanceof ApiError && error.status === 404) {
        finishDelete(cardId);
        return;
      }
      // Keep the dialog open so the failure stays attached to the action.
      notify(error instanceof Error ? error.message : "Delete failed", true);
    },
  });

  const closeDeleteDialog = () => {
    setDeleteTarget(null);
    deleteMutation.reset();
  };

  const uploadMutation = useMutation({
    mutationFn: ({ cardId, file }: { cardId: string; file: File }) => uploadAttachment(cardId, file),
    onSuccess: (_data, vars) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.cardId) });
      if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
    },
  });

  // Description edits do not start runs, but the board list shows the description
  // excerpt on cards, so refresh both the open drawer and the board snapshot.
  const editMutation = useMutation({
    mutationFn: updateCard,
    onSuccess: (data, vars) => {
      // Seed the drawer from the mutation response so the new description shows
      // immediately instead of flashing the previous one until the refetch.
      queryClient.setQueryData<CardResponse>(queryKeys.card(vars.card_id), (prev) => {
        const card = {
          ...(prev?.card ?? data.card),
          ...data.card,
          workspace: prev?.card.workspace ?? data.workspace ?? null,
        };
        return {
          ...(prev ?? {}),
          card,
          runs: data.runs ?? prev?.runs,
          workspace: data.workspace ?? prev?.workspace ?? null,
        };
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.card_id) });
      if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
    },
  });

  const labelMutation = useMutation({
    mutationFn: (vars: {
      cardId: string;
      action: "add" | "remove";
      title: string;
      color?: string;
    }) =>
      vars.action === "add"
        ? addCardLabel(vars.cardId, vars.title, vars.color)
        : removeCardLabel(vars.cardId, vars.title),
    onSuccess: (data, vars) => {
      queryClient.setQueryData<CardResponse>(queryKeys.card(vars.cardId), (prev) => ({
        ...(prev ?? {}),
        card: { ...(prev?.card ?? data.card), ...data.card },
        runs: data.runs ?? prev?.runs,
        workspace: data.workspace ?? prev?.workspace ?? null,
      }));
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.cardId) });
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
    },
  });

  // Renaming/recoloring/deleting a label touches every card on the board, so
  // refresh the board snapshot and the open drawer instead of a single card.
  const boardLabelMutation = useMutation({
    // Edit and delete return different payloads; callers only await success.
    mutationFn: (vars: {
      action: "edit" | "delete";
      labelId: string;
      patch?: { title?: string; color?: string | null };
    }): Promise<unknown> =>
      vars.action === "edit"
        ? editBoardLabel(vars.labelId, vars.patch ?? {})
        : deleteBoardLabel(vars.labelId),
    onSuccess: () => {
      if (hashCardId) void queryClient.invalidateQueries({ queryKey: queryKeys.card(hashCardId) });
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
    },
  });

  // Audits are requested from the card drawer, not by dropping the card into a
  // column: refresh both the drawer and the board so the live "Auditing" status
  // and any new audit labels/comments appear as soon as the run starts.
  const auditMutation = useMutation({
    mutationFn: (cardId: string) => requestAudit(cardId),
    onSuccess: (_data, cardId) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(cardId) });
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
      notify("Audit requested");
    },
    onError: (error) => {
      notify(error instanceof Error ? error.message : "Audit request failed", true);
    },
  });

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  /**
   * Create the card first, then upload any queued files sequentially and
   * persist their Markdown in one description update. A failed upload keeps
   * the new card and reports via the toast (the card-created toast already
   * fired from the mutation's `onSuccess`).
   */
  const submitNewCard = async (input: {
    title: string;
    description: string;
    listId: string;
    labels: SelectedLabelPayload[];
    blockerIds: string[];
    files: File[];
  }) => {
    if (!effectiveBoardId) return;
    setNewCardError(null);

    let created: CardResponse;
    try {
      created = await createMutation.mutateAsync({
        board_id: effectiveBoardId,
        list_id: input.listId,
        title: input.title,
        description: input.description,
        labels: input.labels,
        ...(input.blockerIds.length > 0 ? { blocker_ids: input.blockerIds } : {}),
      });
    } catch {
      // createMutation.onError feeds `newCardError`; swallow the rejection here.
      return;
    }

    const cardId = created.card.id;
    if (input.files.length === 0) return;

    // Seed the open drawer so the appended image Markdown shows immediately.
    const seedCard = (updated: CardResponse) => {
      queryClient.setQueryData<CardResponse>(queryKeys.card(cardId), (previous) => {
        const card = {
          ...(previous?.card ?? updated.card),
          ...updated.card,
          workspace: previous?.card.workspace ?? updated.workspace ?? null,
        };
        return {
          ...(previous ?? {}),
          card,
          runs: updated.runs ?? previous?.runs,
          workspace: updated.workspace ?? previous?.workspace ?? null,
        };
      });
    };

    setCreateUploading(true);
    // Kept outside the try so a partial failure can still persist the
    // attachments that already uploaded.
    let nextDescription = input.description;
    let uploadedAny = false;
    try {
      for (const file of input.files) {
        const response = await uploadAttachment(cardId, file);
        nextDescription = insertMarkdownAt(
          nextDescription,
          uploadMarkdown({
            ...response.attachment,
            is_image: response.attachment.is_image ?? false,
          }),
          nextDescription.length,
        ).value;
        uploadedAny = true;
      }
      const updated = await updateCard({ card_id: cardId, description: nextDescription });
      seedCard(updated);
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(cardId) });
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
    } catch (error) {
      // A later upload or the final persist failed after earlier uploads
      // succeeded. Best-effort persist the accumulated description so those
      // attachments stay linked, wrapped so it never masks the original error.
      if (uploadedAny) {
        try {
          const updated = await updateCard({ card_id: cardId, description: nextDescription });
          seedCard(updated);
        } catch {
          // Ignore: the card is already created; report the original failure.
        }
      }
      // Uploaded attachments still belong to the card even if the description
      // update failed, so refresh the drawer before stopping.
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(cardId) });
      notify(
        `Card created, but image upload failed: ${
          error instanceof Error ? error.message : "unknown error"
        }`,
        true,
      );
    } finally {
      setCreateUploading(false);
    }
  };

  const cardMap = useMemo(() => {
    const map = new Map<string, Card>();
    for (const card of board?.cards ?? []) map.set(card.id, card);
    return map;
  }, [board]);

  const labels = useMemo(() => {
    // Prefer the board label snapshot (includes labels not yet on any card);
    // fall back to deriving the set from cards for older backends.
    if (board?.labels) return selectableLabels(board.labels);

    const seen = new Map<string, { id: string; title: string; color: string | null }>();
    for (const card of board?.cards ?? []) {
      for (const label of card.labels ?? []) {
        if (!seen.has(label.id)) {
          seen.set(label.id, { id: label.id, title: label.title, color: label.color ?? null });
        }
      }
    }
    return [...seen.values()]
      .filter((label) => !isSyntheticLabel(label.title))
      .sort((a, b) => a.title.localeCompare(b.title));
  }, [board]);

  const filteredCards = useMemo(() => {
    const query = search.trim().toLowerCase();
    return (board?.cards ?? []).filter((card) => {
      if (labelFilter !== "all" && !(card.labels ?? []).some((label) => label.id === labelFilter)) {
        return false;
      }
      if (query) {
        const haystack = [
          card.title,
          card.description ?? "",
          card.list_name,
          cardRef(card),
          card.id,
          ...(card.labels ?? []).map((label) => label.title),
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });
  }, [board, labelFilter, search]);

  const columns = board?.columns ?? [];

  // Range selection follows the order the user sees: board columns with provider
  // order, or the same per-column cards sorted for list view.
  const visibleOrder = useMemo(() => {
    const order: string[] = [];
    for (const column of columns) {
      const columnCards = filteredCards.filter((card) => card.list_id === column.id);
      const ordered =
        viewMode === "list" ? [...columnCards].sort(compareCardsByPosition) : columnCards;
      for (const card of ordered) order.push(card.id);
    }
    return order;
  }, [columns, filteredCards, viewMode]);

  useEffect(() => {
    setSelectedIds(new Set());
    selectedAnchorRef.current = null;
  }, [effectiveBoardId]);

  const boardCardIds = useMemo(() => (board?.cards ?? []).map((card) => card.id), [board]);

  // pruneSelection returns the same set when nothing changed, so polling does
  // not rerender the board on every refetch.
  useEffect(() => {
    setSelectedIds((prev) => pruneSelection(prev, boardCardIds));
  }, [boardCardIds]);

  const clearSelection = () => {
    setSelectedIds(new Set());
    selectedAnchorRef.current = null;
  };

  const handleToggleSelect = (cardId: string) => {
    const wasSelected = selectedIds.has(cardId);
    setSelectedIds((prev) => toggleSelection(prev, cardId));
    selectedAnchorRef.current = wasSelected ? null : cardId;
  };

  const handleModifierSelect = (cardId: string, mode: "toggle" | "range") => {
    if (mode === "toggle") {
      handleToggleSelect(cardId);
      return;
    }
    const anchor = selectedAnchorRef.current ?? cardId;
    setSelectedIds((prev) => extendSelection(prev, visibleOrder, anchor, cardId));
  };

  const selectAll = () => setSelectedIds(new Set(visibleOrder));

  // Bulk actions are one request per card (no bulk route), so each loop keeps
  // per-card failures and leaves only those selected. Cards already in the
  // target column are skipped: a move would only reorder them to the bottom.
  const bulkMoveMutation = useMutation({
    mutationFn: async (listId: string) => {
      const moved: string[] = [];
      const failures: string[] = [];
      for (const cardId of selectedIds) {
        if (cardMap.get(cardId)?.list_id === listId) continue;
        try {
          await moveCard(cardId, listId);
          moved.push(cardId);
        } catch (error) {
          failures.push(error instanceof Error ? error.message : "Move failed");
        }
      }
      return { moved, failures };
    },
    onSuccess: ({ moved, failures }, listId) => {
      const name = columns.find((column) => column.id === listId)?.name;
      if (isNeedsActionColumn(name)) {
        for (const cardId of moved) suppress(cardId);
      }
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const cardId of moved) next.delete(cardId);
        return next;
      });
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
      if (failures.length) {
        notify(
          `Moved ${moved.length} of ${moved.length + failures.length} cards: ${failures[0]}`,
          true,
        );
      } else {
        notify(`Moved ${moved.length} card${moved.length === 1 ? "" : "s"}`);
      }
    },
  });

  const bulkDeleteMutation = useMutation({
    mutationFn: async () => {
      const deleted: string[] = [];
      const failures: string[] = [];
      for (const cardId of selectedIds) {
        try {
          await deleteCard(cardId);
          deleted.push(cardId);
        } catch (error) {
          // Already gone is a success from the user's point of view.
          if (error instanceof ApiError && error.status === 404) {
            deleted.push(cardId);
          } else {
            failures.push(error instanceof Error ? error.message : "Delete failed");
          }
        }
      }
      return { deleted, failures };
    },
    onSuccess: ({ deleted, failures }) => {
      for (const cardId of deleted) purgeCardCache(cardId);
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const cardId of deleted) next.delete(cardId);
        return next;
      });
      if (hashCardId && deleted.includes(hashCardId)) setCardHash(null);
      if (effectiveBoardId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.boards });
      setBulkDeleteOpen(false);
      if (failures.length) {
        notify(
          `Deleted ${deleted.length} of ${deleted.length + failures.length} cards: ${failures[0]}`,
          true,
        );
      } else {
        notify(`Deleted ${deleted.length} card${deleted.length === 1 ? "" : "s"}`);
      }
    },
  });

  const activeSummary = boardsQuery.data?.boards.find((summary) => summary.id === effectiveBoardId);
  const boardName = board?.name ?? activeSummary?.name;

  const clearAllFilters = () => {
    setSearch("");
    setLabelFilter("all");
  };

  const reloadForNewBuild = () => window.location.reload();

  // Dismiss is per announced build id: a later build re-arms the banner.
  const dismissBuildBanner = () => {
    if (!staleBuildId) return;
    setDismissedBuildId(staleBuildId);
    writeDismissedBuild(staleBuildId);
  };

  const showUpdateBanner = !!staleBuildId && staleBuildId !== dismissedBuildId;

  // Copy for the delete confirmation tracks whichever card was requested.
  const deletePrompt = deleteCardPrompt(deleteTarget?.title ?? "");

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const mod = event.metaKey || event.ctrlKey;
      if (mod && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (!paletteOpen) {
          setNewCard({ open: false });
          setNewCardError(null);
          setSidebarOpen(false);
        }
        setPaletteOpen((open) => !open);
        return;
      }
      if (event.defaultPrevented || paletteOpen || newCard.open || hashCardId || !effectiveBoardId) return;
      if (event.key === "Escape") {
        const target = event.target as HTMLElement | null;
        if (
          target &&
          (target.tagName === "INPUT" ||
            target.tagName === "TEXTAREA" ||
            target.isContentEditable)
        ) {
          return;
        }
        clearSelection();
        return;
      }
      if (event.key !== "n" && event.key !== "N") return;
      if (mod || event.altKey || event.shiftKey) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      event.preventDefault();
      setNewCard({ open: true, listId: columns[0]?.id });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [paletteOpen, newCard.open, hashCardId, effectiveBoardId, columns]);

  const onDragStart = (event: DragStartEvent) => {
    const card = cardMap.get(String(event.active.id));
    if (!card) return;
    if (effectiveBoardId) {
      const key = queryKeys.board(effectiveBoardId);
      // Abort any in-flight poll without reverting the cache; a revert here
      // would undo a just-placed preview from a previous drop.
      void queryClient.cancelQueries({ queryKey: key }, { revert: false });
      dragSnapshotRef.current = queryClient.getQueryData<BoardData>(key) ?? null;
    }
    setActiveDragCard(card);
    setOverListId(card.list_id);
    setDropPreview(null);
    setDragBusy(true);
  };

  const onDragOver = (event: DragOverEvent) => {
    if (!effectiveBoardId) return;
    const key = queryKeys.board(effectiveBoardId);
    const cache = queryClient.getQueryData<BoardData>(key);
    const activeId = String(event.active.id);
    const overId = event.over ? String(event.over.id) : null;

    if (!cache) {
      setOverListId(null);
      setDropPreview(null);
      return;
    }

    const liveCard = cache.cards.find((card) => card.id === activeId);
    const activeListId = liveCard?.list_id ?? null;

    // over === active is dnd-kit's zero-displacement anchor (keyboard start, or
    // a drag that barely crossed activation). Keep the live position untouched.
    if (overId === activeId) {
      setOverListId(liveCard?.list_id ?? null);
      setDropPreview(null);
      return;
    }

    const target = overId ? resolveDropTarget(overId, cache.cards, activeId) : null;
    setOverListId(target ? target.listId : null);

    // Hover only highlights the column. Never re-parent the active card here:
    // moving it between SortableContexts mid-drag makes dnd-kit's
    // useDerivedTransform loop until React throws "Maximum update depth
    // exceeded". The final placement is computed once in onDragEnd.
    //
    // The insertion preview below is visual only (React state + CSS
    // transforms). The updater keeps an unchanged slot referentially stable so
    // a jittering `over` target cannot schedule a pointless rerender.
    const preview = overId
      ? previewDropTarget(overId, filteredCards, activeId, activeListId)
      : null;
    setDropPreview((prev) =>
      prev?.listId === preview?.listId && prev?.index === preview?.index ? prev : preview,
    );
  };

  const clearDragState = () => {
    dragSnapshotRef.current = null;
    setActiveDragCard(null);
    setOverListId(null);
    setDropPreview(null);
    setDragBusy(false);
  };

  const onDragEnd = (event: DragEndEvent) => {
    const key = effectiveBoardId ? queryKeys.board(effectiveBoardId) : null;
    const cache = key ? queryClient.getQueryData<BoardData>(key) : undefined;
    const snapshot = dragSnapshotRef.current;
    const activeId = String(event.active.id);
    const overId = event.over ? String(event.over.id) : null;

    if (!key || !cache || !overId) {
      if (key && snapshot) queryClient.setQueryData(key, snapshot);
      clearDragState();
      return;
    }

    // Resolve the whole move once, against the drag-start snapshot: hovering no
    // longer re-parents the card, so the snapshot is the only stable base.
    const base = snapshot?.cards ?? cache.cards;
    let plan = planDrop(base, overId, activeId);

    // On the top band of an empty lane dnd-kit can resolve `over` back to the
    // source lane even though onDragOver highlighted the real target, so retry
    // against the highlighted lane before treating the drop as a no-op.
    const activeListId = base.find((card) => card.id === activeId)?.list_id;
    if (overListId && activeListId && overListId !== activeListId && (!plan || plan.unchanged)) {
      plan = planDrop(base, `${COLUMN_DROP_PREFIX}${overListId}`, activeId) ?? plan;
    }

    if (!plan) {
      if (snapshot) queryClient.setQueryData(key, snapshot);
      clearDragState();
      return;
    }

    if (plan.unchanged) {
      clearDragState();
      return;
    }

    const listName = cache.columns.find((column) => column.id === plan.listId)?.name;

    // Place the card in its final slot BEFORE clearing the overlay. dnd-kit's
    // AnimationManager measures the last overlay node in a layout effect after
    // the React commit, so the drop animation must already have a destination.
    queryClient.setQueryData<BoardData>(key, {
      ...cache,
      cards: moveCardInList(
        base,
        activeId,
        plan.listId,
        plan.index,
        plan.position,
        listName,
      ),
    });
    setActiveDragCard(null);
    setOverListId(null);
    setDropPreview(null);

    // dragBusy stays true until the mutation settles (polling stays paused).
    moveMutation.mutate({
      cardId: activeId,
      listId: plan.listId,
      position: plan.position,
      snapshot,
    });
  };

  const onDragCancel = () => {
    if (effectiveBoardId && dragSnapshotRef.current) {
      queryClient.setQueryData(queryKeys.board(effectiveBoardId), dragSnapshotRef.current);
    }
    clearDragState();
  };

  // The preview index excludes the active card, which still occupies its old
  // slot in its own column: add one there so the slot lands after it.
  const activeListId = activeDragCard?.list_id ?? null;
  const previewIndex =
    dropPreview == null
      ? null
      : dropPreview.listId === activeListId
        ? dropPreview.index + 1
        : dropPreview.index;

  return (
    <div className="kb-board kb-shell">
      <Sidebar
        boards={boardsQuery.data?.boards ?? []}
        activeBoardId={effectiveBoardId}
        liveBoardIds={liveBoardIds}
        needsByBoard={needsByBoard}
        openByBoard={openByBoard}
        loading={boardsQuery.isLoading}
        open={sidebarOpen}
        onSelectBoard={selectBoard}
        onClose={() => setSidebarOpen(false)}
      />

      <div className="kb-shell-main">
        <TopBar
          boardName={boardName}
          boardMode={board?.mode}
          live={boardHasActive(board)}
          viewMode={viewMode}
          onViewModeChange={setViewMode}
          search={search}
          onSearchChange={setSearch}
          labels={labels}
          labelFilter={labelFilter}
          onLabelFilterChange={setLabelFilter}
          canCreate={!!effectiveBoardId}
          refreshing={refreshing}
          soundOn={soundOn}
          onToggleSound={toggleSound}
          onNewCard={() => setNewCard({ open: true, listId: columns[0]?.id })}
          onRefresh={() => void handleRefresh()}
          onOpenSidebar={() => setSidebarOpen(true)}
          onClearAll={clearAllFilters}
        />

        {showUpdateBanner ? (
          <UpdateBanner onReload={reloadForNewBuild} onDismiss={dismissBuildBanner} />
        ) : null}

        {selectedIds.size > 0 ? (
          <SelectionBar
            count={selectedIds.size}
            allSelected={
              visibleOrder.length > 0 && visibleOrder.every((cardId) => selectedIds.has(cardId))
            }
            columns={columns}
            busy={bulkMoveMutation.isPending || bulkDeleteMutation.isPending}
            onSelectAll={selectAll}
            onClear={clearSelection}
            onMove={(listId) => bulkMoveMutation.mutate(listId)}
            onDelete={() => {
              bulkDeleteMutation.reset();
              setBulkDeleteOpen(true);
            }}
          />
        ) : null}

        {boardsQuery.isError ? (
          <ErrorNotice error={boardsQuery.error} onRetry={() => void boardsQuery.refetch()} />
        ) : boardsQuery.isLoading ? (
          <LoadingColumns count={4} lines={4} />
        ) : !boardsQuery.data?.boards.length ? (
          <EmptyState>No boards available. Create one from the Boards page.</EmptyState>
        ) : boardQuery.isError ? (
          <ErrorNotice error={boardQuery.error} onRetry={() => void boardQuery.refetch()} />
        ) : boardQuery.isLoading || !board ? (
          <LoadingColumns count={5} lines={5} />
        ) : viewMode === "board" ? (
          <DndContext
            sensors={sensors}
            collisionDetection={boardCollisionDetection}
            onDragStart={onDragStart}
            onDragOver={onDragOver}
            onDragEnd={onDragEnd}
            onDragCancel={onDragCancel}
          >
            <div
              className={`kb-columns${panning ? " kb-panning" : ""}`}
              onPointerDown={onBoardPointerDown}
            >
              {columns.map((column) => (
                <BoardColumn
                  key={column.id}
                  column={column}
                  cards={filteredCards.filter((card) => card.list_id === column.id)}
                  activeCardId={activeDragCard?.id ?? null}
                  isDropTarget={overListId === column.id}
                  previewIndex={dropPreview?.listId === column.id ? previewIndex : null}
                  previewCard={activeDragCard}
                  overrides={collapseOverrides}
                  needsSeen={needsSeen}
                  onToggleCard={(cardId, doneColumn) =>
                    commitCollapse(toggleCardOverride(collapseOverrides, cardId, doneColumn))
                  }
                  onSetColumn={(cardIds, collapsed) =>
                    commitCollapse(setColumnOverrides(collapseOverrides, cardIds, collapsed))
                  }
                  onOpenCard={setCardHash}
                  onAddCard={(listId) => setNewCard({ open: true, listId })}
                  selectedIds={selectedIds}
                  onToggleSelect={handleToggleSelect}
                  onModifierSelect={handleModifierSelect}
                />
              ))}
            </div>
            <DragOverlay
              dropAnimation={{ duration: 190, easing: "cubic-bezier(0.2, 0, 0, 1)" }}
            >
              {activeDragCard ? <CardTileView card={activeDragCard} onOpen={() => undefined} overlay /> : null}
            </DragOverlay>
          </DndContext>
        ) : (
          <ListView
            columns={columns}
            cards={filteredCards}
            movePending={moveMutation.isPending}
            onOpenCard={setCardHash}
            onMove={(cardId, listId) => {
              const name = columns.find((column) => column.id === listId)?.name;
              if (isNeedsActionColumn(name)) suppress(cardId);
              moveMutation.mutate({ cardId, listId });
            }}
            needsSeen={needsSeen}
            selectedIds={selectedIds}
            onToggleSelect={handleToggleSelect}
            onModifierSelect={handleModifierSelect}
          />
        )}
      </div>

      <NewCardModal
        open={newCard.open}
        columns={columns}
        cards={board?.cards ?? []}
        initialListId={newCard.listId}
        labels={labels}
        triggerLabel={board?.trigger_label}
        pending={createMutation.isPending || createUploading}
        error={newCardError}
        onClose={() => {
          setNewCard({ open: false });
          setNewCardError(null);
        }}
        onCreate={submitNewCard}
        onLabelSave={(labelId, patch) =>
          boardLabelMutation.mutateAsync({ action: "edit", labelId, patch })
        }
        onLabelDelete={(labelId) =>
          boardLabelMutation.mutateAsync({ action: "delete", labelId })
        }
      />

      {hashCardId ? (
        <CardDrawer
          cardId={hashCardId}
          columns={columns}
          cards={board?.cards ?? []}
          labels={labels}
          onLabelChange={(cardId, action, title, color) =>
            labelMutation.mutateAsync({ cardId, action, title, color })
          }
          labelPending={labelMutation.isPending}
          onLabelSave={(labelId, patch) =>
            boardLabelMutation.mutateAsync({ action: "edit", labelId, patch })
          }
          onLabelDelete={(labelId) =>
            boardLabelMutation.mutateAsync({ action: "delete", labelId })
          }
          triggerLabel={board?.trigger_label}
          boardId={effectiveBoardId}
          boardActive={drawerBoardActive}
          onClose={() => setCardHash(null)}
          onMove={(cardId, listId) => {
            const name = columns.find((column) => column.id === listId)?.name;
            if (isNeedsActionColumn(name)) suppress(cardId);
            moveMutation.mutate({ cardId, listId });
          }}
          movePending={moveMutation.isPending}
          onComment={(cardId, text) => commentMutation.mutateAsync({ cardId, text })}
          commentPending={commentMutation.isPending}
          onInterrupt={(cardId, text) => interruptMutation.mutateAsync({ cardId, text })}
          interruptPending={interruptMutation.isPending}
          onStop={(cardId) => stopMutation.mutateAsync(cardId)}
          stopPending={stopMutation.isPending}
          onResetSession={(cardId) => resetSessionMutation.mutateAsync(cardId)}
          resetSessionPending={resetSessionMutation.isPending}
          onUpload={(cardId, file) => uploadMutation.mutateAsync({ cardId, file })}
          uploadPending={uploadMutation.isPending}
          onEdit={(cardId, patch) => editMutation.mutateAsync({ card_id: cardId, ...patch })}
          editPending={editMutation.isPending}
          onAudit={(cardId) => auditMutation.mutateAsync(cardId)}
          auditPending={auditMutation.isPending}
          onRequestDelete={(card) => {
            // Clear any stale error/success from a previous delete attempt.
            deleteMutation.reset();
            setDeleteTarget(card);
          }}
          notify={notify}
        />
      ) : null}

      <ConfirmDialog
        open={deleteTarget !== null}
        title={deletePrompt.heading}
        body={deletePrompt.body}
        confirmLabel={deletePrompt.confirm}
        pending={deleteMutation.isPending}
        error={deleteMutation.error}
        onConfirm={() => {
          if (deleteTarget) deleteMutation.mutate(deleteTarget.id);
        }}
        onClose={closeDeleteDialog}
      />

      <ConfirmDialog
        open={bulkDeleteOpen}
        title={`Delete ${selectedIds.size} selected card${selectedIds.size === 1 ? "" : "s"}?`}
        body={`Permanently delete ${selectedIds.size} selected card${
          selectedIds.size === 1 ? "" : "s"
        }? Cards with a live run cannot be deleted. This cannot be undone.`}
        confirmLabel={`Delete ${selectedIds.size} card${selectedIds.size === 1 ? "" : "s"}`}
        pending={bulkDeleteMutation.isPending}
        onConfirm={() => bulkDeleteMutation.mutate()}
        onClose={() => {
          // Escape/backdrop must not reset the mutation mid-flight: clearing
          // isPending would re-enable the bar over ids still being deleted.
          if (bulkDeleteMutation.isPending) return;
          setBulkDeleteOpen(false);
          bulkDeleteMutation.reset();
        }}
      />

      <CommandPalette
        open={paletteOpen}
        boards={boardsQuery.data?.boards ?? []}
        cards={board?.cards ?? []}
        currentBoardName={board?.name}
        activeBoardId={effectiveBoardId}
        onClose={() => setPaletteOpen(false)}
        onSelectBoard={selectBoard}
        onSelectCard={(cardId) => {
          setCardHash(cardId);
          setPaletteOpen(false);
        }}
      />

      {toast ? (
        <div className={`kb-toast${toast.error ? " kb-toast-error" : ""}`} role="status">
          {toast.text}
        </div>
      ) : null}
    </div>
  );
}
