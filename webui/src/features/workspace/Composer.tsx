import { useEffect, useRef, type FormEvent, type KeyboardEvent } from "react";
import type { SessionDraft } from "../../types/api";
import { ArrowUpIcon } from "../../components/Icons";

interface ComposerProps {
  draft: SessionDraft;
  disabled: boolean;
  sendingChat: boolean;
  sendingTask: boolean;
  activeStatusLabel: string;
  onChangeDraft: (next: SessionDraft) => void;
  onSubmitChat: () => void;
  onSubmitTask: () => void;
}

export function Composer({
  draft,
  disabled,
  sendingChat,
  sendingTask,
  activeStatusLabel,
  onChangeDraft,
  onSubmitChat,
  onSubmitTask,
}: ComposerProps) {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const composingRef = useRef(false);

  const isTaskMode = draft.mode === "task";
  const mainValue = isTaskMode ? draft.taskGoal : draft.text;

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) {
      return;
    }
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  }, [mainValue, isTaskMode]);

  const canSubmit =
    !disabled &&
    Boolean(mainValue.trim()) &&
    (isTaskMode ? !sendingTask : !sendingChat && !activeStatusLabel);

  function handleModeSwitch(mode: "chat" | "task") {
    onChangeDraft({ ...draft, mode });
    window.requestAnimationFrame(() => textareaRef.current?.focus());
  }

  function handleMainChange(value: string) {
    if (isTaskMode) {
      onChangeDraft({ ...draft, taskGoal: value });
    } else {
      onChangeDraft({ ...draft, text: value });
    }
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (
      event.key === "Enter" &&
      !event.shiftKey &&
      !event.nativeEvent.isComposing &&
      !composingRef.current &&
      event.keyCode !== 229
    ) {
      event.preventDefault();
      if (canSubmit) {
        if (isTaskMode) {
          onSubmitTask();
        } else {
          onSubmitChat();
        }
      }
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    if (isTaskMode) {
      onSubmitTask();
    } else {
      onSubmitChat();
    }
  }

  const hintText = isTaskMode
    ? "任务独立在后台运行，切换会话不会中断。"
    : activeStatusLabel
      ? `${activeStatusLabel} · 可继续编辑下一条草稿，或切换会话。`
      : "Enter 发送 · Shift + Enter 换行";

  const buttonLabel = isTaskMode
    ? sendingTask
      ? "创建中…"
      : "创建任务"
    : sendingChat
      ? "提交中…"
      : "发送";

  return (
    <form className="composer-wrapper" onSubmit={handleSubmit}>
      <div className="composer-card">
        <div className="composer-top-bar">
          <div className="segmented-control" role="group" aria-label="输入模式">
            <button
              type="button"
              className="segmented-btn"
              aria-pressed={!isTaskMode}
              onClick={() => handleModeSwitch("chat")}
            >
              对话
            </button>
            <button
              type="button"
              className="segmented-btn"
              aria-pressed={isTaskMode}
              onClick={() => handleModeSwitch("task")}
            >
              后台任务
            </button>
          </div>
          <span className="composer-hint">{hintText}</span>
        </div>

        {isTaskMode ? (
          <div className="composer-task-fields">
            <label className="field">
              <span className="field-label">任务标题（可选）</span>
              <input
                className="input"
                maxLength={120}
                placeholder="为这个目标起个名字"
                value={draft.title}
                onChange={(event) => onChangeDraft({ ...draft, title: event.target.value })}
              />
            </label>
            <label className="field">
              <span className="field-label">验收标准（可选，每行一条）</span>
              <input
                className="input"
                placeholder="怎样才算完成？"
                value={draft.acceptance}
                onChange={(event) => onChangeDraft({ ...draft, acceptance: event.target.value })}
              />
            </label>
          </div>
        ) : null}

        <textarea
          ref={textareaRef}
          id="chat-input"
          className="composer-textarea"
          rows={1}
          aria-label={isTaskMode ? "后台任务目标" : "消息"}
          placeholder={
            isTaskMode ? "描述任务目标，svior 将在后台持续执行…" : "向 svior 发送消息…"
          }
          value={mainValue}
          onChange={(event) => handleMainChange(event.target.value)}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onKeyDown={handleKeyDown}
        />

        <div className="composer-bottom-bar">
          <span className="muted-text" style={{ fontSize: 11.5 }}>
            svior · 本地持久会话
          </span>
          <button type="submit" className="btn btn-primary btn-sm" disabled={!canSubmit}>
            <span>{buttonLabel}</span>
            <ArrowUpIcon size={13} />
          </button>
        </div>
      </div>
    </form>
  );
}
