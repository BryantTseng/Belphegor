import { useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import type { BoardSummary, Card } from "../types";
import { useEscape } from "../hooks";
import { cardRef } from "../utils";

interface Props {
  open: boolean;
  boards: BoardSummary[];
  cards: Card[];
  currentBoardName?: string;
  activeBoardId?: string | null;
  onClose: () => void;
  onSelectBoard: (boardId: string) => void;
  onSelectCard: (cardId: string) => void;
}

type Item =
  | { kind: "board"; id: string; label: string; meta: string }
  | { kind: "card"; id: string; label: string; meta: string };

export function CommandPalette({
  open,
  boards,
  cards,
  currentBoardName,
  activeBoardId,
  onClose,
  onSelectBoard,
  onSelectCard,
}: Props) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);

  useEscape(open, onClose);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIndex(0);
    const id = window.requestAnimationFrame(() => inputRef.current?.focus());
    return () => window.cancelAnimationFrame(id);
  }, [open]);

  const boardItems = useMemo<Item[]>(() => {
    const q = query.trim().toLowerCase();
    return boards
      .filter((board) => !q || board.name.toLowerCase().includes(q))
      .map((board) => ({
        kind: "board",
        id: board.id,
        label: board.name,
        meta: [
          `${board.card_count} ${board.card_count === 1 ? "card" : "cards"}`,
          board.id === activeBoardId ? "current board" : null,
        ]
          .filter(Boolean)
          .join(" · "),
      }));
  }, [boards, query, activeBoardId]);

  const cardItems = useMemo<Item[]>(() => {
    const q = query.trim().toLowerCase();
    return cards
      .filter((card) => {
        if (!q) return true;
        const haystack = [
          card.title,
          card.list_name,
          cardRef(card),
          card.id,
          ...(card.labels ?? []).map((label) => label.title),
        ]
          .join(" ")
          .toLowerCase();
        return haystack.includes(q);
      })
      .map((card) => ({
        kind: "card",
        id: card.id,
        label: card.title,
        meta: [`#${cardRef(card)}`, card.list_name].filter(Boolean).join(" · "),
      }));
  }, [cards, query]);

  const items = useMemo(() => [...boardItems, ...cardItems], [boardItems, cardItems]);

  useEffect(() => {
    setActiveIndex((index) => (index >= items.length ? 0 : index));
  }, [items.length]);

  useEffect(() => {
    const node = resultsRef.current?.querySelector<HTMLElement>(`[data-index="${activeIndex}"]`);
    node?.scrollIntoView({ block: "nearest" });
  }, [activeIndex]);

  if (!open) return null;

  const run = (item: Item | undefined) => {
    if (!item) return;
    if (item.kind === "board") onSelectBoard(item.id);
    else onSelectCard(item.id);
    onClose();
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActiveIndex((index) => (items.length ? (index + 1) % items.length : 0));
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setActiveIndex((index) => (items.length ? (index - 1 + items.length) % items.length : 0));
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      run(items[activeIndex]);
    }
  };

  const activeId = items.length ? `kb-palette-item-${activeIndex}` : undefined;

  return (
    <div className="kb-palette-backdrop" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <div
        className="kb-palette"
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="kb-palette-search">
          <span className="kb-palette-search-icon" aria-hidden="true">⌘</span>
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder="Jump to a board or card…"
            aria-label="Jump to a board or card"
            role="combobox"
            aria-expanded="true"
            aria-controls="kb-palette-results"
            aria-autocomplete="list"
            aria-activedescendant={activeId}
          />
          <span className="kb-kbd">Esc</span>
        </div>

        <div className="kb-palette-results" id="kb-palette-results" role="listbox" ref={resultsRef}>
          {boardItems.length > 0 ? <div className="kb-palette-section">Boards</div> : null}
          {boardItems.map((item, index) => (
            <button
              key={`board-${item.id}`}
              type="button"
              id={`kb-palette-item-${index}`}
              data-index={index}
              role="option"
              aria-selected={index === activeIndex}
              className={`kb-palette-item${index === activeIndex ? " kb-palette-item-active" : ""}`}
              onMouseEnter={() => setActiveIndex(index)}
              onClick={() => run(item)}
            >
              <span className="kb-palette-item-main">{item.label}</span>
              <span className="kb-palette-item-meta">{item.meta}</span>
            </button>
          ))}

          {cardItems.length > 0 ? (
            <div className="kb-palette-section">
              Cards{currentBoardName ? <span> · {currentBoardName}</span> : null}
            </div>
          ) : null}
          {cardItems.map((item, index) => {
            const globalIndex = boardItems.length + index;
            return (
              <button
                key={`card-${item.id}`}
                type="button"
                id={`kb-palette-item-${globalIndex}`}
                data-index={globalIndex}
                role="option"
                aria-selected={globalIndex === activeIndex}
                className={`kb-palette-item${globalIndex === activeIndex ? " kb-palette-item-active" : ""}`}
                onMouseEnter={() => setActiveIndex(globalIndex)}
                onClick={() => run(item)}
              >
                <span className="kb-palette-item-main">{item.label}</span>
                <span className="kb-palette-item-meta">{item.meta}</span>
              </button>
            );
          })}

          {items.length === 0 ? <div className="kb-palette-empty">No matches.</div> : null}
        </div>

        <div className="kb-palette-foot">
          <span><span className="kb-kbd">↑</span><span className="kb-kbd">↓</span> navigate</span>
          <span><span className="kb-kbd">↵</span> open</span>
          <span><span className="kb-kbd">Esc</span> close</span>
        </div>
      </div>
    </div>
  );
}
