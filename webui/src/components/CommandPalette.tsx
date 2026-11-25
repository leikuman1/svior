/** Keyboard-first Command Palette (Ctrl+K / Cmd+K) for sessions, pages, and desktop actions. */

import { useEffect, useMemo, useRef, useState } from "react";
import { SearchIcon } from "./Icons";

export interface CommandItem {
  id: string;
  group: "快捷操作" | "页面导航" | "最近会话";
  label: string;
  hint?: string;
  keywords?: string;
  onSelect: () => void;
}

interface CommandPaletteProps {
  open: boolean;
  items: CommandItem[];
  onClose: () => void;
}

export function CommandPalette({ open, items, onClose }: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    if (!keyword) {
      return items;
    }
    return items.filter((item) => {
      const haystack = `${item.label} ${item.hint ?? ""} ${item.keywords ?? ""} ${item.group}`.toLowerCase();
      return haystack.includes(keyword);
    });
  }, [items, query]);

  useEffect(() => {
    if (!open) {
      return;
    }
    previousFocusRef.current = document.activeElement as HTMLElement | null;
    setQuery("");
    setActiveIndex(0);
    const frame = window.requestAnimationFrame(() => inputRef.current?.focus());
    return () => {
      window.cancelAnimationFrame(frame);
      if (previousFocusRef.current?.isConnected) {
        previousFocusRef.current.focus({ preventScroll: true });
      }
    };
  }, [open]);

  useEffect(() => {
    if (activeIndex >= filtered.length) {
      setActiveIndex(Math.max(0, filtered.length - 1));
    }
  }, [activeIndex, filtered.length]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        setActiveIndex((idx) => (filtered.length > 0 ? (idx + 1) % filtered.length : 0));
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        setActiveIndex((idx) =>
          filtered.length > 0 ? (idx - 1 + filtered.length) % filtered.length : 0,
        );
      } else if (event.key === "Enter") {
        const chosen = filtered[activeIndex];
        if (chosen) {
          event.preventDefault();
          onClose();
          chosen.onSelect();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, filtered, activeIndex, onClose]);

  if (!open) {
    return null;
  }

  let lastGroup = "";

  return (
    <div className="modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="palette-card"
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="palette-input-row">
          <SearchIcon size={15} style={{ color: "var(--ink-muted)", flexShrink: 0 }} />
          <input
            ref={inputRef}
            className="palette-input"
            placeholder="搜索会话、页面或快捷操作…"
            aria-label="搜索命令或会话"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActiveIndex(0);
            }}
          />
          <kbd className="kbd-chip">Esc</kbd>
        </div>

        <div className="palette-list" role="listbox" aria-label="匹配结果">
          {filtered.length === 0 ? (
            <p className="muted-text" style={{ padding: "16px 14px", margin: 0 }}>
              没有匹配的命令或会话。
            </p>
          ) : (
            filtered.map((item, index) => {
              const showGroup = item.group !== lastGroup;
              lastGroup = item.group;
              const isSelected = index === activeIndex;
              return (
                <div key={item.id}>
                  {showGroup ? <div className="palette-group-label">{item.group}</div> : null}
                  <button
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`palette-item${isSelected ? " is-selected" : ""}`}
                    onMouseEnter={() => setActiveIndex(index)}
                    onClick={() => {
                      onClose();
                      item.onSelect();
                    }}
                  >
                    <span className="palette-item-label">{item.label}</span>
                    {item.hint ? <span className="palette-item-hint">{item.hint}</span> : null}
                  </button>
                </div>
              );
            })
          )}
        </div>

        <div className="palette-footer">
          <span>↑↓ 选择 · Enter 执行</span>
          <span>⌘K / Ctrl+K</span>
        </div>
      </div>
    </div>
  );
}
