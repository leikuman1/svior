import { useEffect, useState } from "react";
import type { AppSnapshot, PublicConfig } from "../../types/api";
import {
  approveExploration,
  proposeExploration,
  rejectExploration,
} from "../../api/endpoints";
import { formatPrettyValue } from "../../utils/format";
import { Badge } from "../../components/Badge";

interface ExplorationViewProps {
  config: PublicConfig | null;
  snapshot: AppSnapshot | null;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onRefresh: () => void;
  onNotice: (text: string, isError?: boolean) => void;
}

const ELIGIBLE_STATES = new Set(["proposed", "pending", "pending_review", "draft"]);

export function ExplorationView({
  config,
  snapshot,
  onSaveConfig,
  onRefresh,
  onNotice,
}: ExplorationViewProps) {
  const [enabled, setEnabled] = useState(false);
  const [goal, setGoal] = useState("");
  const [maxTasks, setMaxTasks] = useState(3);
  const [maxTokens, setMaxTokens] = useState(20000);
  const [maxSeconds, setMaxSeconds] = useState(600);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!config) {
      return;
    }
    const ex = config.exploration ?? {};
    setEnabled(Boolean(ex.enabled));
    setGoal(ex.goal ?? "");
    setMaxTasks(ex.max_tasks_per_day ?? 3);
    setMaxTokens(ex.max_tokens_per_day ?? 20000);
    setMaxSeconds(ex.max_task_seconds ?? 600);
  }, [config]);

  if (!config) {
    return (
      <div className="secondary-scroll">
        <div className="secondary-container">
          <p className="muted-text">正在读取配置…</p>
        </div>
      </div>
    );
  }

  const proposals = snapshot?.exploration?.proposals ?? [];
  const selected = proposals.find((item) => item.id === selectedId) ?? proposals[0] ?? null;

  async function handleSaveCharter() {
    if (!config) {
      return;
    }
    const trimmedGoal = goal.trim();
    if (enabled && !trimmedGoal) {
      onNotice("启用自主探索前请填写探索目标。", true);
      return;
    }
    setBusy(true);
    try {
      await onSaveConfig(config._revision, {
        exploration: {
          enabled,
          goal: trimmedGoal,
          max_tasks_per_day: Number(maxTasks),
          max_tokens_per_day: Number(maxTokens),
          max_task_seconds: Number(maxSeconds),
        },
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleProposeNow() {
    setBusy(true);
    try {
      await proposeExploration();
      onNotice("提案已生成。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBusy(false);
    }
  }

  async function handleDecision(proposalId: string, approve: boolean) {
    setBusy(true);
    try {
      if (approve) {
        await approveExploration(proposalId);
        onNotice("提案已批准执行。");
      } else {
        await rejectExploration(proposalId);
        onNotice("提案已拒绝。");
      }
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>自主探索</h2>
          <p>默认关闭。开启章程后仅生成探索提案，所有实验均需人工审核批准后才执行。</p>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>自主探索章程</h3>
          </div>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(event) => setEnabled(event.target.checked)}
            />
            <span>启用自主探索（默认关闭）</span>
          </label>
          <label className="field">
            <span className="field-label">探索目标与边界</span>
            <textarea
              className="textarea"
              placeholder="探索目标、问题边界和预期证据…"
              value={goal}
              onChange={(event) => setGoal(event.target.value)}
            />
          </label>
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">每日任务上限</span>
              <input
                type="number"
                min={1}
                className="input"
                value={maxTasks}
                onChange={(event) => setMaxTasks(Number(event.target.value))}
              />
            </label>
            <label className="field">
              <span className="field-label">每日 Token 上限</span>
              <input
                type="number"
                min={1}
                className="input"
                value={maxTokens}
                onChange={(event) => setMaxTokens(Number(event.target.value))}
              />
            </label>
            <label className="field">
              <span className="field-label">单任务时限（秒）</span>
              <input
                type="number"
                min={1}
                className="input"
                value={maxSeconds}
                onChange={(event) => setMaxSeconds(Number(event.target.value))}
              />
            </label>
          </div>
          <div className="action-row">
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => void handleSaveCharter()}
            >
              保存探索设置
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() => void handleProposeNow()}
            >
              现在提出探索提案
            </button>
          </div>
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>提案（{proposals.length}）</h3>
          </div>
          {proposals.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              暂无提案。保存探索章程后，可点击上方按钮请求生成提案。
            </p>
          ) : (
            <>
              <div className="row-list">
                {proposals.slice(0, 200).map((proposal) => {
                  const question = String(proposal.proposal?.question ?? proposal.question ?? proposal.id);
                  const isSelected = selected?.id === proposal.id;
                  return (
                    <div
                      key={proposal.id}
                      role="button"
                      tabIndex={0}
                      className={`row-item is-selectable${isSelected ? " is-selected" : ""}`}
                      onClick={() => setSelectedId(proposal.id)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          setSelectedId(proposal.id);
                        }
                      }}
                    >
                      <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {question}
                      </span>
                      <Badge state={proposal.status} />
                    </div>
                  );
                })}
              </div>

              {selected ? (() => {
                const merged: Record<string, unknown> = {
                  ...(selected.proposal ?? {}),
                  ...selected,
                };
                const detailText = [
                  "question",
                  "hypothesis",
                  "experiment",
                  "acceptance",
                  "task_id",
                  "error",
                ]
                  .map((field) => `${field}: ${formatPrettyValue(merged[field], 2000)}`)
                  .join("\n");
                const eligible = ELIGIBLE_STATES.has(String(selected.status));
                return (
                  <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                    <pre className="raw-pre">{detailText}</pre>
                    <div className="action-row">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        disabled={busy || !eligible}
                        onClick={() => void handleDecision(selected.id, true)}
                      >
                        审核并执行
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={busy || !eligible}
                        onClick={() => void handleDecision(selected.id, false)}
                      >
                        拒绝提案
                      </button>
                    </div>
                  </div>
                );
              })() : null}
            </>
          )}
        </section>
      </div>
    </div>
  );
}
