import { useEffect, useMemo, useRef, useState } from "react";
import type { MutableRefObject } from "react";
import {
  DndContext,
  DragOverlay,
  KeyboardSensor,
  PointerSensor,
  closestCorners,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import type { DragEndEvent, DragOverEvent, DragStartEvent } from "@dnd-kit/core";
import { sortableKeyboardCoordinates } from "@dnd-kit/sortable";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addComment,
  createCard,
  getBoard,
  getBoards,
  moveCard,
  queryKeys,
  updateCard,
  uploadAttachment,
} from "./api";
import type { BoardData, BoardViewMode, Card, CardResponse, CardStatusFilter } from "./types";
import { BoardColumn } from "./components/BoardColumn";
import { CardTileView } from "./components/CardTile";
import { CommandPalette } from "./components/CommandPalette";
import { ListView } from "./components/ListView";
import { NewCardModal } from "./components/NewCardModal";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { EmptyState, ErrorNotice, Skeleton } from "./components/Shared";
import { CardDrawer } from "./CardDrawer";
import {
  cardsInList,
  currentInsertionIndex,
  liveInsertionIndex,
  moveCardInList,
  positionBetween,
  resolveDropTarget,
} from "./dragMove";
import { isSyntheticLabel, selectableLabels } from "./labels";
import type { SelectedLabelPayload } from "./labels";
import { useBoardPan, useHashCardId, useNeedActionAlert } from "./hooks";
import { playNeedActionChime } from "./sound";
import {
  buildNeedsByBoard,
  cardRef,
  insertMarkdownAt,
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
  const hashCardId = useHashCardId();
  const { onPointerDown: onBoardPointerDown, panning } = useBoardPan();
  const [boardId, setBoardId] = useState<string | null>(() => readBoardPref());
  const [labelFilter, setLabelFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState<CardStatusFilter>("all");
  const [search, setSearch] = useState("");
  const [viewMode, setViewMode] = useState<BoardViewMode>("board");
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [activeDragCard, setActiveDragCard] = useState<Card | null>(null);
  const [overListId, setOverListId] = useState<string | null>(null);
  const [dragBusy, setDragBusy] = useState(false);
  const dragSnapshotRef: MutableRefObject<BoardData | null> = useRef<BoardData | null>(null);
  const lastOverTargetRef = useRef<string | null>(null);
  const [newCard, setNewCard] = useState<{ open: boolean; listId?: string }>({ open: false });
  const [newCardError, setNewCardError] = useState<unknown>(null);
  const [createUploading, setCreateUploading] = useState(false);
  const [toast, setToast] = useState<{ text: string; error?: boolean } | null>(null);
  const [soundOn, setSoundOn] = useState(readSoundPref);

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

  const boardQuery = useQuery({
    queryKey: queryKeys.board(effectiveBoardId ?? ""),
    queryFn: ({ signal }) => getBoard(effectiveBoardId ?? "", signal),
    enabled: !!effectiveBoardId,
    refetchInterval: (query) => {
      // A drag (or its drop settling) owns the cache: polling now would race
      // the optimistic placement and make the card visibly jump.
      if (dragBusy) return false;
      return boardHasActive(query.state.data) ? 2_000 : 15_000;
    },
    refetchIntervalInBackground: true,
  });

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

  const counts = useMemo(() => {
    let active = 0;
    let needs = 0;
    const cards = board?.cards ?? [];
    for (const card of cards) {
      if (isActiveHighLevel(card.active ?? null)) active += 1;
      if (isNeedsActionColumn(card.list_name)) needs += 1;
    }
    return { active, needs, total: cards.length };
  }, [board]);

  const filteredCards = useMemo(() => {
    const query = search.trim().toLowerCase();
    return (board?.cards ?? []).filter((card) => {
      if (labelFilter !== "all" && !(card.labels ?? []).some((label) => label.id === labelFilter)) {
        return false;
      }
      const active = isActiveHighLevel(card.active ?? null);
      if (statusFilter === "active" && !active) return false;
      if (statusFilter === "idle" && active) return false;
      if (statusFilter === "needs" && !isNeedsActionColumn(card.list_name)) return false;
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
  }, [board, labelFilter, statusFilter, search]);

  const columns = board?.columns ?? [];
  const activeSummary = boardsQuery.data?.boards.find((summary) => summary.id === effectiveBoardId);
  const boardName = board?.name ?? activeSummary?.name;
  const cardCount = board?.cards.length ?? activeSummary?.card_count ?? 0;

  const clearAllFilters = () => {
    setSearch("");
    setLabelFilter("all");
    setStatusFilter("all");
  };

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
    lastOverTargetRef.current = null;
    setActiveDragCard(card);
    setOverListId(card.list_id);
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
      lastOverTargetRef.current = null;
      return;
    }

    // over === active is dnd-kit's zero-displacement anchor (keyboard start, or
    // a drag that barely crossed activation). Keep the live position untouched.
    if (overId === activeId) {
      const live = cache.cards.find((card) => card.id === activeId);
      setOverListId(live?.list_id ?? null);
      lastOverTargetRef.current = null;
      return;
    }

    const target = overId ? resolveDropTarget(overId, cache.cards, activeId) : null;
    if (!target) {
      setOverListId(null);
      lastOverTargetRef.current = null;
      return;
    }

    setOverListId((current) => (current === target.listId ? current : target.listId));

    const currentCard = cache.cards.find((card) => card.id === activeId);
    if (!currentCard || currentCard.list_id === target.listId) {
      // Same-column hover: dnd-kit's sortable transforms own the preview, so
      // mutating the cache here would fight the animation.
      lastOverTargetRef.current = null;
      return;
    }

    const targetKey = `${target.listId}:${target.index}`;
    if (lastOverTargetRef.current === targetKey) return;
    lastOverTargetRef.current = targetKey;

    const targetCards = cardsInList(cache.cards, target.listId).filter(
      (card) => card.id !== activeId,
    );
    const position = positionBetween(
      targetCards[target.index - 1]?.position ?? null,
      targetCards[target.index]?.position ?? null,
    );
    const targetName = cache.columns.find((column) => column.id === target.listId)?.name;
    queryClient.setQueryData<BoardData>(key, {
      ...cache,
      cards: moveCardInList(cache.cards, activeId, target.listId, target.index, position, targetName),
    });
  };

  const clearDragState = () => {
    dragSnapshotRef.current = null;
    lastOverTargetRef.current = null;
    setActiveDragCard(null);
    setOverListId(null);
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

    // The pointer ended on the card's own placeholder (keyboard start, a
    // near-no-op pointer drag, or a cross-column preview left it under the
    // cursor). Keep the live position instead of rolling back or shifting it.
    if (overId === activeId) {
      const current = currentInsertionIndex(cache.cards, activeId);
      if (!current) {
        clearDragState();
        return;
      }
      const snapshotCard = snapshot?.cards.find((card) => card.id === activeId);
      const snapshotIndex =
        snapshot && snapshotCard
          ? cardsInList(snapshot.cards, snapshotCard.list_id).findIndex(
              (card) => card.id === activeId,
            )
          : -1;
      // `current.index` counts the cards before the active card, i.e. the
      // slot it already occupies among the list with the active card removed.
      const unchanged =
        !!snapshotCard &&
        snapshotCard.list_id === current.listId &&
        snapshotIndex === current.index;

      if (unchanged || !snapshot) {
        clearDragState();
        return;
      }

      const liveCards = cardsInList(cache.cards, current.listId).filter(
        (card) => card.id !== activeId,
      );
      const position = positionBetween(
        liveCards[current.index - 1]?.position ?? null,
        liveCards[current.index]?.position ?? null,
      );
      const listName = cache.columns.find((column) => column.id === current.listId)?.name;

      // Commit whatever the live preview already shows (e.g. it moved the card
      // into another list) so a self-over does not undo a valid move.
      queryClient.setQueryData<BoardData>(key, {
        ...cache,
        cards: moveCardInList(
          cache.cards,
          activeId,
          current.listId,
          current.index,
          position,
          listName,
        ),
      });
      setActiveDragCard(null);
      setOverListId(null);
      lastOverTargetRef.current = null;

      moveMutation.mutate({
        cardId: activeId,
        listId: current.listId,
        position,
        snapshot,
      });
      return;
    }

    const target = resolveDropTarget(overId, cache.cards, activeId);
    if (!target) {
      if (snapshot) queryClient.setQueryData(key, snapshot);
      clearDragState();
      return;
    }

    const originalCard = snapshot?.cards.find((card) => card.id === activeId);
    const originalIndex =
      snapshot && originalCard
        ? cardsInList(snapshot.cards, originalCard.list_id).findIndex(
            (card) => card.id === activeId,
          )
        : -1;

    const targetCards = cardsInList(cache.cards, target.listId).filter(
      (card) => card.id !== activeId,
    );
    // Derive the slot from the live cache: a cross-column preview has already
    // moved the card into the target list, so using the snapshot here would
    // drop it one slot above dnd-kit's preview.
    const dropIndex = liveInsertionIndex(target, cache.cards, activeId, targetCards.length);
    // The snapshot still decides whether anything changed; its index includes
    // the active card, matching the drop index's arrayMove semantics.
    const unchanged =
      !!originalCard && originalCard.list_id === target.listId && originalIndex === dropIndex;

    if (unchanged || !snapshot) {
      clearDragState();
      return;
    }

    const position = positionBetween(
      targetCards[dropIndex - 1]?.position ?? null,
      targetCards[dropIndex]?.position ?? null,
    );
    const targetName = cache.columns.find((column) => column.id === target.listId)?.name;

    // Place the card in its final slot BEFORE clearing the overlay. dnd-kit's
    // AnimationManager measures the last overlay node in a layout effect after
    // the React commit, so the drop animation must already have a destination.
    queryClient.setQueryData<BoardData>(key, {
      ...cache,
      cards: moveCardInList(cache.cards, activeId, target.listId, dropIndex, position, targetName),
    });
    setActiveDragCard(null);
    setOverListId(null);
    lastOverTargetRef.current = null;

    // dragBusy stays true until the mutation settles (polling stays paused).
    moveMutation.mutate({
      cardId: activeId,
      listId: target.listId,
      position,
      snapshot,
    });
  };

  const onDragCancel = () => {
    if (effectiveBoardId && dragSnapshotRef.current) {
      queryClient.setQueryData(queryKeys.board(effectiveBoardId), dragSnapshotRef.current);
    }
    clearDragState();
  };

  return (
    <div className="kb-board kb-shell">
      <Sidebar
        boards={boardsQuery.data?.boards ?? []}
        activeBoardId={effectiveBoardId}
        activeBoardCardCount={board ? counts.total : undefined}
        liveBoardIds={liveBoardIds}
        needsByBoard={needsByBoard}
        statusFilter={statusFilter}
        totalCount={counts.total}
        activeCount={counts.active}
        needsCount={counts.needs}
        loading={boardsQuery.isLoading}
        open={sidebarOpen}
        onSelectBoard={selectBoard}
        onStatusFilterChange={setStatusFilter}
        onClose={() => setSidebarOpen(false)}
      />

      <div className="kb-shell-main">
        <TopBar
          boardName={boardName}
          cardCount={cardCount}
          live={boardHasActive(board)}
          viewMode={viewMode}
          onViewModeChange={setViewMode}
          search={search}
          onSearchChange={setSearch}
          labels={labels}
          labelFilter={labelFilter}
          onLabelFilterChange={setLabelFilter}
          statusFilter={statusFilter}
          onStatusFilterChange={setStatusFilter}
          canCreate={!!effectiveBoardId}
          refreshing={boardsQuery.isFetching || boardQuery.isFetching}
          soundOn={soundOn}
          onToggleSound={toggleSound}
          onNewCard={() => setNewCard({ open: true, listId: columns[0]?.id })}
          onRefresh={() => {
            void boardsQuery.refetch();
            if (effectiveBoardId) void boardQuery.refetch();
          }}
          onOpenSidebar={() => setSidebarOpen(true)}
          onClearAll={clearAllFilters}
        />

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
            collisionDetection={closestCorners}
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
                  onOpenCard={setCardHash}
                  onAddCard={(listId) => setNewCard({ open: true, listId })}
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
          />
        )}
      </div>

      <NewCardModal
        open={newCard.open}
        columns={columns}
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
      />

      {hashCardId ? (
        <CardDrawer
          cardId={hashCardId}
          columns={columns}
          boardId={effectiveBoardId}
          onClose={() => setCardHash(null)}
          onMove={(cardId, listId) => {
            const name = columns.find((column) => column.id === listId)?.name;
            if (isNeedsActionColumn(name)) suppress(cardId);
            moveMutation.mutate({ cardId, listId });
          }}
          movePending={moveMutation.isPending}
          onComment={(cardId, text) => commentMutation.mutateAsync({ cardId, text })}
          commentPending={commentMutation.isPending}
          onUpload={(cardId, file) => uploadMutation.mutateAsync({ cardId, file })}
          uploadPending={uploadMutation.isPending}
          onEdit={(cardId, patch) => editMutation.mutateAsync({ card_id: cardId, ...patch })}
          editPending={editMutation.isPending}
          notify={notify}
        />
      ) : null}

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
