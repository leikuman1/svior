import { useEffect, useRef, useState, type FormEvent } from "react";

interface RenameDialogProps {
  open: boolean;
  initialTitle: string;
  busy: boolean;
  onClose: () => void;
  onSave: (title: string) => Promise<void>;
}

export function RenameDialog({ open, initialTitle, busy, onClose, onSave }: RenameDialogProps) {
  const [title, setTitle] = useState(initialTitle);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) {
      return;
    }
    setTitle(initialTitle);
    const frame = window.requestAnimationFrame(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, initialTitle]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const trimmed = title.trim();
    if (!trimmed || busy) {
      return;
    }
    void onSave(trimmed);
  }

  return (
    <div className="modal-backdrop" role="presentation" onClick={onClose}>
      <form
        className="modal-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="rename-dialog-title"
        onClick={(event) => event.stopPropagation()}
        onSubmit={handleSubmit}
      >
        <h2 id="rename-dialog-title">重命名会话</h2>
        <label className="field">
          <span className="field-label">会话名称</span>
          <input
            ref={inputRef}
            className="input"
            maxLength={120}
            required
            autoComplete="off"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>
        <div className="modal-actions">
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy || !title.trim()}>
            保存名称
          </button>
        </div>
      </form>
    </div>
  );
}
