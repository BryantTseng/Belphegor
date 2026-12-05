import { useEffect, useMemo, useState } from "react";
import {
  DndContext,
  DragOverlay,
  KeyboardSensor,
  PointerSensor,
  closestCorners,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import type { DragEndEvent, DragStartEvent } from "@dnd-kit/core";
import { sortableKeyboardCoordinates } from "@dnd-kit/sortable";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addComment,
  createCard,
  getBoard,
  getBoards,
  moveCard,
  queryKeys,
  uploadAttachment,
} from "./api";
import type { BoardData, BoardViewMode, Card, CardStatusFilter } from "./types";
import { BoardColumn } from "./components/BoardColumn";
import { CardTileView } from "./components/CardTile";
import { CommandPalette } from "./components/CommandPalette";
import { ListView } from "./components/ListView";
import { NewCardModal } from "./components/NewCardModal";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { EmptyState, ErrorNotice, Skeleton } from "./components/Shared";
import { CardDrawer } from "./CardDrawer";
import { isSyntheticLabel, selectableLabels } from "./labels";
import { useBoardPan, useHashCardId } from "./hooks";
import {
  cardRef,
  isActiveHighLevel,
  isNeedsActionColumn,
  readBoardPref,
  setCardHash,
  writeBoardPref,
} from "./utils";

function boardHasActive(board: BoardData | undefined): boolean {
  return !!board?.cards.some((card) => isActiveHighLevel(card.active ?? null));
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
  const [newCard, setNewCard] = useState<{ open: boolean; listId?: string }>({ open: false });
  const [newCardError, setNewCardError] = useState<unknown>(null);
  const [toast, setToast] = useState<{ text: string; error?: boolean } | null>(null);

  const notify = (text: string, error = false) => {
    setToast({ text, error });
    window.setTimeout(() => setToast(null), 3200);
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
    refetchInterval: (query) => (boardHasActive(query.state.data) ? 2_000 : 15_000),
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
      })),
  });

  const board = boardQuery.data;

  const liveBoardIds = useMemo(() => {
    const ids = new Set<string>();
    if (effectiveBoardId && boardHasActive(board)) ids.add(effectiveBoardId);
    for (const query of livenessQueries) {
      if (query.data && boardHasActive(query.data)) ids.add(query.data.id);
    }
    return ids;
  }, [board, effectiveBoardId, livenessQueries]);

  const selectBoard = (id: string) => {
    if (id !== effectiveBoardId) setCardHash(null);
    setBoardId(id);
    writeBoardPref(id);
    setSidebarOpen(false);
    setPaletteOpen(false);
  };

  const moveMutation = useMutation({
    mutationFn: ({ cardId, listId }: { cardId: string; listId: string }) => moveCard(cardId, listId),
    onMutate: async ({ cardId, listId }) => {
      if (!effectiveBoardId) return { previous: undefined };
      const key = queryKeys.board(effectiveBoardId);
      await queryClient.cancelQueries({ queryKey: key });
      const previous = queryClient.getQueryData<BoardData>(key);
      const targetName = previous?.columns.find((column) => column.id === listId)?.name;
      if (previous) {
        queryClient.setQueryData<BoardData>(key, {
          ...previous,
          cards: previous.cards.map((card) =>
            card.id === cardId
              ? { ...card, list_id: listId, list_name: targetName ?? card.list_name }
              : card,
          ),
        });
      }
      return { previous };
    },
    onError: (error, _vars, context) => {
      if (effectiveBoardId && context?.previous) {
        queryClient.setQueryData(queryKeys.board(effectiveBoardId), context.previous);
      }
      notify(error instanceof Error ? error.message : "Move failed", true);
    },
    onSettled: (_data, _error, vars) => {
      if (effectiveBoardId) void queryClient.invalidateQueries({ queryKey: queryKeys.board(effectiveBoardId) });
      void queryClient.invalidateQueries({ queryKey: queryKeys.card(vars.cardId) });
    },
  });

  const createMutation = useMutation({
    mutationFn: createCard,
    onSuccess: (response) => {
      setNewCard({ open: false });
      setNewCardError(null);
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

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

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
    setActiveDragCard(card ?? null);
  };

  const onDragEnd = (event: DragEndEvent) => {
    setActiveDragCard(null);
    const overId = event.over ? String(event.over.id) : null;
    if (!overId) return;
    const card = cardMap.get(String(event.active.id));
    if (!card) return;
    const targetListId = overId.startsWith("col:")
      ? overId.slice("col:".length)
      : cardMap.get(overId)?.list_id;
    if (!targetListId || targetListId === card.list_id) return;
    moveMutation.mutate({ cardId: card.id, listId: targetListId });
  };

  return (
    <div className="kb-board kb-shell">
      <Sidebar
        boards={boardsQuery.data?.boards ?? []}
        activeBoardId={effectiveBoardId}
        activeBoardCardCount={board ? counts.total : undefined}
        liveBoardIds={liveBoardIds}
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
            onDragEnd={onDragEnd}
            onDragCancel={() => setActiveDragCard(null)}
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
                  onOpenCard={setCardHash}
                  onAddCard={(listId) => setNewCard({ open: true, listId })}
                />
              ))}
            </div>
            <DragOverlay>
              {activeDragCard ? <CardTileView card={activeDragCard} onOpen={() => undefined} overlay /> : null}
            </DragOverlay>
          </DndContext>
        ) : (
          <ListView
            columns={columns}
            cards={filteredCards}
            movePending={moveMutation.isPending}
            onOpenCard={setCardHash}
            onMove={(cardId, listId) => moveMutation.mutate({ cardId, listId })}
          />
        )}
      </div>

      <NewCardModal
        open={newCard.open}
        columns={columns}
        initialListId={newCard.listId}
        labels={labels}
        triggerLabel={board?.trigger_label}
        pending={createMutation.isPending}
        error={newCardError}
        onClose={() => {
          setNewCard({ open: false });
          setNewCardError(null);
        }}
        onCreate={({ title, description, listId, labels: selectedLabels }) => {
          if (!effectiveBoardId) return;
          createMutation.mutate({
            board_id: effectiveBoardId,
            list_id: listId,
            title,
            description,
            labels: selectedLabels,
          });
        }}
      />

      {hashCardId ? (
        <CardDrawer
          cardId={hashCardId}
          columns={columns}
          boardId={effectiveBoardId}
          onClose={() => setCardHash(null)}
          onMove={(cardId, listId) => moveMutation.mutate({ cardId, listId })}
          movePending={moveMutation.isPending}
          onComment={(cardId, text) => commentMutation.mutateAsync({ cardId, text })}
          commentPending={commentMutation.isPending}
          onUpload={(cardId, file) => uploadMutation.mutateAsync({ cardId, file })}
          uploadPending={uploadMutation.isPending}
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
