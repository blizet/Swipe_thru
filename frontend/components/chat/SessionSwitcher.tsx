"use client";

import { useEffect, useRef, useState } from "react";
import { Pencil, Plus, Trash2 } from "lucide-react";

export type SessionSummary = {
  session_id: string;
  title: string;
  message_count: number;
  status: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};

type SessionSwitcherProps = {
  /** Mode label shown before the active session's title, e.g. "Brainstorm" or "Shape". */
  label: string;
  sessions: SessionSummary[];
  activeSessionId: string | null;
  loading?: boolean;
  disabled?: boolean;
  onSelect: (sessionId: string) => void;
  onCreate: () => void;
  onRename: (sessionId: string, title: string) => void;
  onDelete: (sessionId: string) => void;
};

function relativeTime(iso: string | undefined): string {
  const t = Date.parse(String(iso || ""));
  if (!Number.isFinite(t)) return "";
  const diffMs = Date.now() - t;
  const mins = Math.round(diffMs / 60000);
  if (mins < 1) return "now";
  if (mins < 60) return `${mins}m`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.round(hours / 24);
  return `${days}d`;
}

export function SessionSwitcher({
  label,
  sessions,
  activeSessionId,
  loading = false,
  disabled = false,
  onSelect,
  onCreate,
  onRename,
  onDelete,
}: SessionSwitcherProps) {
  const [open, setOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editValue, setEditValue] = useState("");
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDocClick = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
        setEditingId(null);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [open]);

  const active = sessions.find((s) => s.session_id === activeSessionId) || null;
  const triggerLabel = active?.title?.trim() || (loading ? "Loading…" : "New session");

  return (
    <div className="session-switcher" ref={rootRef}>
      <button
        type="button"
        className="mode-select__btn session-switcher__btn"
        aria-haspopup="listbox"
        aria-expanded={open}
        disabled={disabled}
        onClick={(event) => {
          event.stopPropagation();
          setOpen((v) => !v);
        }}
      >
        <span className="mode-select__label session-switcher__label">
          {label}: {triggerLabel}
        </span>
        <svg
          className={`mode-select__caret${open ? " is-open" : ""}`}
          viewBox="0 0 24 24"
          width="12"
          height="12"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <polyline points="6 9 12 15 18 9" />
        </svg>
      </button>

      {open ? (
        <div
          className="session-switcher__menu"
          role="listbox"
          aria-label={`${label} sessions`}
          onClick={(event) => event.stopPropagation()}
        >
          <div className="session-switcher__scroll">
            {sessions.length ? (
              sessions.map((s) => {
                const selected = s.session_id === activeSessionId;
                const isEditing = editingId === s.session_id;
                return (
                  <div
                    key={s.session_id}
                    className={`session-switcher__item${
                      selected ? " session-switcher__item--selected" : ""
                    }`}
                  >
                    {isEditing ? (
                      <input
                        className="session-switcher__rename-input"
                        autoFocus
                        value={editValue}
                        onChange={(event) => setEditValue(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter") {
                            event.preventDefault();
                            const title = editValue.trim();
                            if (title && title !== s.title) onRename(s.session_id, title);
                            setEditingId(null);
                          } else if (event.key === "Escape") {
                            setEditingId(null);
                          }
                        }}
                        onBlur={() => setEditingId(null)}
                      />
                    ) : (
                      <button
                        type="button"
                        role="option"
                        aria-selected={selected}
                        className="session-switcher__item-name"
                        onClick={() => {
                          onSelect(s.session_id);
                          setOpen(false);
                        }}
                      >
                        <span className="session-switcher__item-title">
                          {s.title?.trim() || "Untitled"}
                        </span>
                        <span className="session-switcher__item-meta">
                          {relativeTime(s.updated_at || s.created_at)}
                        </span>
                      </button>
                    )}
                    {!isEditing ? (
                      <span className="session-switcher__item-actions">
                        <button
                          type="button"
                          className="session-switcher__item-action"
                          aria-label="Rename session"
                          onClick={(event) => {
                            event.stopPropagation();
                            setEditingId(s.session_id);
                            setEditValue(s.title || "");
                          }}
                        >
                          <Pencil size={12} strokeWidth={2} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          className="session-switcher__item-action session-switcher__item-action--danger"
                          aria-label="Delete session"
                          onClick={(event) => {
                            event.stopPropagation();
                            onDelete(s.session_id);
                          }}
                        >
                          <Trash2 size={12} strokeWidth={2} aria-hidden="true" />
                        </button>
                      </span>
                    ) : null}
                  </div>
                );
              })
            ) : (
              <p className="session-switcher__empty">No sessions yet.</p>
            )}
          </div>
          <button
            type="button"
            className="session-switcher__create"
            onClick={() => {
              onCreate();
              setOpen(false);
            }}
          >
            <Plus size={13} strokeWidth={2.25} aria-hidden="true" />
            New session
          </button>
        </div>
      ) : null}
    </div>
  );
}

export default SessionSwitcher;
