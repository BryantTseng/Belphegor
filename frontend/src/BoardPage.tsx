import { useMemo, useState } from "react";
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
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addComment,
  createCard,
  getBoard,
  getBoards,
  moveCard,
  queryKeys,
} from "./api";
import type { BoardData, Card } from "./types";
import { BoardColumn } from "./components/BoardColumn";
import { CardTile } from "./components/CardTile";
import { NewCardModal } from "./components/NewCardModal";
import { EmptyState, ErrorNotice, Skeleton, Spinner } from "./components/Shared";
import { CardDrawer } from "./CardDrawer";
import { useHashCardId } from "./hooks";
import {
  isActiveHighLevel,
  readBoardPref,
  setCardHash,
  writeBoardPref,
} from "./utils";

type StatusFilter = "all" | "active" | "idle";

function boardHasActive(board: BoardData | undefined): boolean {
  return !!board?.cards.some((card) => isActiveHighLevel(card.active ?? null));
}

export function BoardPage() {
  const queryClient = useQueryClient();
  const hashCardId = useHashCardId();
  const [boardId, setBoardId] = useState<string | null>(() => readBoardPref());
  const [labelFilter, setLabelFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [search, setSearch] = useState("");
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

  const effectiveBoardId = boardId ?? boardsQuery.data?.boards[0]?.id ?? null;

  const boardQuery = useQuery({
    queryKey: queryKeys.board(effectiveBoardId ?? ""),
    queryFn: ({ signal }) => getBoard(effectiveBoardId ?? "", signal),
    enabled: !!effectiveBoardId,
    refetchInterval: (query) => (boardHasActive(query.state.data) ? 2_000 : 15_000),
  });

  const board = boardQuery.data;

  const selectBoard = (id: string) => {
    setBoardId(id);
    writeBoardPref(id);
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
    const seen = new Map<string, string>();
    for (const card of board?.cards ?? []) {
      for (const label of card.labels ?? []) seen.set(label.id, label.title);
    }
    return [...seen.entries()].sort((a, b) => a[1].localeCompare(b[1]));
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
      if (query) {
        const haystack = [
          card.title,
          card.description ?? "",
          card.list_name,
          ...(card.labels ?? []).map((label) => label.title),
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });
  }, [board, labelFilter, statusFilter, search]);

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

  const columns = board?.columns ?? [];
  const activeCount = board?.cards.filter((card) => isActiveHighLevel(card.active ?? null)).length ?? 0;

  return (
    <div className="kb-board">
      <div className="kb-toolbar">
        <div className="kb-toolbar-group">
          <label className="kb-inline-field">
            <span>Board</span>
            <select
              value={effectiveBoardId ?? ""}
              onChange={(e) => selectBoard(e.target.value)}
              disabled={!boardsQuery.data?.boards.length}
              aria-label="Select board"
            >
              {(boardsQuery.data?.boards ?? []).map((b) => (
                <option key={b.id} value={b.id}>
                  {b.name} ({b.card_count})
                </option>
              ))}
            </select>
          </label>
          {boardHasActive(board) ? (
            <span className="kb-live-pill">
              <Spinner label="Run active" /> live
            </span>
          ) : null}
        </div>

        <div className="kb-toolbar-group kb-filters">
          <input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Filter cards…"
            aria-label="Filter cards"
          />
          <select
            value={labelFilter}
            onChange={(e) => setLabelFilter(e.target.value)}
            aria-label="Filter by label"
          >
            <option value="all">All labels</option>
            {labels.map(([id, title]) => (
              <option key={id} value={id}>
                {title}
              </option>
            ))}
          </select>
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as StatusFilter)}
            aria-label="Filter by status"
          >
            <option value="all">All statuses</option>
            <option value="active">Running ({activeCount})</option>
            <option value="idle">Idle</option>
          </select>
          <button
            type="button"
            className="kb-btn"
            onClick={() => {
              void boardsQuery.refetch();
              if (effectiveBoardId) void boardQuery.refetch();
            }}
          >
            Refresh
          </button>
          <button
            type="button"
            className="kb-btn kb-btn-primary"
            onClick={() => setNewCard({ open: true, listId: columns[0]?.id })}
            disabled={!effectiveBoardId}
          >
            New card
          </button>
        </div>
      </div>

      {boardsQuery.isError ? (
        <ErrorNotice error={boardsQuery.error} onRetry={() => void boardsQuery.refetch()} />
      ) : boardsQuery.isLoading ? (
        <div className="kb-columns">
          {Array.from({ length: 4 }, (_, i) => (
            <div className="kb-column" key={i}>
              <Skeleton lines={4} />
            </div>
          ))}
        </div>
      ) : !boardsQuery.data?.boards.length ? (
        <EmptyState>No boards available. Create one from the Boards page.</EmptyState>
      ) : boardQuery.isError ? (
        <ErrorNotice error={boardQuery.error} onRetry={() => void boardQuery.refetch()} />
      ) : boardQuery.isLoading || !board ? (
        <div className="kb-columns">
          {Array.from({ length: 5 }, (_, i) => (
            <div className="kb-column" key={i}>
              <Skeleton lines={5} />
            </div>
          ))}
        </div>
      ) : (
        <DndContext
          sensors={sensors}
          collisionDetection={closestCorners}
          onDragStart={onDragStart}
          onDragEnd={onDragEnd}
          onDragCancel={() => setActiveDragCard(null)}
        >
          <div className="kb-columns">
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
            {activeDragCard ? <CardTile card={activeDragCard} onOpen={() => undefined} overlay /> : null}
          </DragOverlay>
        </DndContext>
      )}

      <NewCardModal
        open={newCard.open}
        columns={columns}
        initialListId={newCard.listId}
        pending={createMutation.isPending}
        error={newCardError}
        onClose={() => {
          setNewCard({ open: false });
          setNewCardError(null);
        }}
        onCreate={({ title, description, listId }) => {
          if (!effectiveBoardId) return;
          createMutation.mutate({
            board_id: effectiveBoardId,
            list_id: listId,
            title,
            description,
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
          notify={notify}
        />
      ) : null}

      {toast ? (
        <div className={`kb-toast${toast.error ? " kb-toast-error" : ""}`} role="status">
          {toast.text}
        </div>
      ) : null}
    </div>
  );
}
