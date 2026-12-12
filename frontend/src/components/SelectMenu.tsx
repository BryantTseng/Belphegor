import { useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";

import { useEscape } from "../hooks";
import {
  moveActiveIndex,
  selectedOptionIndex,
  typeaheadIndex,
} from "../selectMenu";
import type { SelectMenuOption } from "../selectMenu";

export interface SelectMenuProps {
  value: string;
  options: ReadonlyArray<SelectMenuOption>;
  onChange: (id: string) => void;
  ariaLabel: string;
  disabled?: boolean;
  align?: "start" | "end";
  className?: string;
  title?: string;
}

export function SelectMenu({
  value,
  options,
  onChange,
  ariaLabel,
  disabled = false,
  align = "start",
  className,
  title,
}: SelectMenuProps) {
  const uid = useId();
  const popupId = `kb-menu-${uid.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [up, setUp] = useState(false);
  const [maxHeight, setMaxHeight] = useState<number | null>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popupRef = useRef<HTMLUListElement>(null);
  const typedRef = useRef<{ query: string; at: number }>({ query: "", at: 0 });

  const selectedIndex = selectedOptionIndex(options, value);
  const selected = selectedIndex >= 0 ? options[selectedIndex] : undefined;

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const wrapper = wrapperRef.current;
      const target = event.target;
      if (wrapper && target instanceof Node && !wrapper.contains(target)) {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    popupRef.current
      ?.querySelector<HTMLElement>('[data-active="true"]')
      ?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  const openMenu = (preferLast: boolean) => {
    const initial =
      options.length === 0
        ? -1
        : preferLast
          ? options.length - 1
          : selectedIndex >= 0
            ? selectedIndex
            : 0;
    setActive(initial);

    const trigger = triggerRef.current;
    if (trigger && typeof window !== "undefined") {
      const rect = trigger.getBoundingClientRect();
      const below = window.innerHeight - rect.bottom - 14;
      const above = rect.top - 14;
      const flip = below < 260;
      setUp(flip);
      setMaxHeight(Math.max(160, flip ? above : below));
    } else {
      setUp(false);
      setMaxHeight(null);
    }
    setOpen(true);
  };

  const closeMenu = (refocus: boolean) => {
    setOpen(false);
    if (refocus) triggerRef.current?.focus();
  };

  // Register with the console's overlay stack so Escape closes the menu
  // before the drawer or modal that contains it.
  useEscape(open, () => closeMenu(true));

  const choose = (index: number) => {
    const option = options[index];
    if (!option) return;
    // Picking the current value again must not reissue the change (a card move
    // would reorder the card); just dismiss the menu.
    if (option.id !== value) onChange(option.id);
    closeMenu(true);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;

    if (!open) {
      if (event.key === "ArrowDown" || event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        openMenu(false);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        openMenu(true);
      }
      return;
    }

    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        setActive((current) => moveActiveIndex(current, 1, options.length));
        return;
      case "ArrowUp":
        event.preventDefault();
        setActive((current) => moveActiveIndex(current, -1, options.length));
        return;
      case "Home":
        event.preventDefault();
        if (options.length > 0) setActive(0);
        return;
      case "End":
        event.preventDefault();
        if (options.length > 0) setActive(options.length - 1);
        return;
      case "Enter":
      case " ":
        event.preventDefault();
        choose(active);
        return;
      case "Escape":
        event.preventDefault();
        event.stopPropagation();
        closeMenu(true);
        return;
      case "Tab":
        closeMenu(false);
        return;
      default:
        break;
    }

    if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const now = Date.now();
      const previous = typedRef.current;
      const query = (now - previous.at <= 500 ? previous.query : "") + event.key;
      typedRef.current = { query, at: now };
      const next = typeaheadIndex(options, query, active);
      if (next >= 0) setActive(next);
    }
  };

  const wrapperClass = [
    "kb-menu",
    className,
    align === "end" ? "kb-menu-align-end" : "",
    up ? "kb-menu-up" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const popupStyle =
    maxHeight != null && maxHeight < 320 ? { maxHeight: `${maxHeight}px` } : undefined;

  return (
    <div ref={wrapperRef} className={wrapperClass}>
      <button
        ref={triggerRef}
        type="button"
        className="kb-menu-trigger"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={popupId}
        aria-label={ariaLabel}
        aria-activedescendant={
          open && active >= 0 && active < options.length ? `${popupId}-${active}` : undefined
        }
        disabled={disabled}
        title={title}
        onClick={() => (open ? closeMenu(false) : openMenu(false))}
        onKeyDown={handleKeyDown}
      >
        {selected?.color ? (
          <span
            className="kb-menu-dot"
            style={{ backgroundColor: selected.color }}
            aria-hidden="true"
          />
        ) : null}
        <span className="kb-menu-value">{selected ? selected.label : value}</span>
        <svg
          className="kb-menu-chevron"
          width="10"
          height="6"
          viewBox="0 0 10 6"
          aria-hidden="true"
          focusable="false"
        >
          <path
            d="M1 1l4 4 4-4"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.6"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
      {open ? (
        <ul
          ref={popupRef}
          className="kb-menu-popup"
          role="listbox"
          aria-label={ariaLabel}
          id={popupId}
          style={popupStyle}
        >
          {options.map((option, index) => {
            const isSelected = option.id === value;
            return (
              <li
                key={option.id}
                id={`${popupId}-${index}`}
                className="kb-menu-option"
                role="option"
                aria-selected={isSelected}
                data-active={index === active ? "true" : undefined}
                title={option.title ?? undefined}
                onClick={() => choose(index)}
              >
                {option.color ? (
                  <span
                    className="kb-menu-option-dot"
                    style={{ backgroundColor: option.color }}
                    aria-hidden="true"
                  />
                ) : null}
                <span className="kb-menu-option-label">{option.label}</span>
                {isSelected ? (
                  <span className="kb-menu-check" aria-hidden="true">
                    ✓
                  </span>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </div>
  );
}
