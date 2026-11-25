import { useEffect, useState } from "react";
import type { PolicyRuleConfig, PublicConfig } from "../../types/api";

const TOOL_NAMES = ["read", "glob", "grep", "write", "edit", "bash"] as const;

const SCOPE_OPTIONS = [
  { label: "默认", value: "default" },
  { label: "本地", value: "session:local" },
  { label: "用户", value: "user" },
  { label: "群聊", value: "group" },
  { label: "会话", value: "session" },
] as const;

interface GovernanceViewProps {
  config: PublicConfig | null;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onNotice: (text: string, isError?: boolean) => void;
}

function splitRuleMatch(rawMatch: string): { scope: string; identifier: string } {
  if (rawMatch === "default" || rawMatch === "session:local") {
    return { scope: rawMatch, identifier: "" };
  }
  const [scope, ...rest] = rawMatch.split(":");
  return { scope: scope || "default", identifier: rest.join(":") };
}

export function GovernanceView({ config, onSaveConfig, onNotice }: GovernanceViewProps) {
  const [maxAutoPerRun, setMaxAutoPerRun] = useState(5);
  const [maxAutoPerMinute, setMaxAutoPerMinute] = useState(10);
  const [rules, setRules] = useState<PolicyRuleConfig[]>([]);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!config) {
      return;
    }
    setMaxAutoPerRun(config.governance?.auto_policy?.max_auto_per_run ?? 5);
    setMaxAutoPerMinute(config.governance?.auto_policy?.max_auto_per_minute ?? 10);
    const loadedRules = structuredClone(config.governance?.rules ?? []);
    setRules(loadedRules);
    setSelectedIndex(loadedRules.length > 0 ? 0 : -1);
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

  const autoEnabled = config.governance?.auto_mode === true;
  const selectedRule = selectedIndex >= 0 ? rules[selectedIndex] : null;

  function updateSelectedRule(updater: (current: PolicyRuleConfig) => PolicyRuleConfig) {
    setRules((prev) =>
      prev.map((item, idx) => (idx === selectedIndex ? updater(item) : item)),
    );
  }

  async function handleToggleAuto() {
    if (!config) {
      return;
    }
    setBusy(true);
    try {
      await onSaveConfig(config._revision, {
        governance: { auto_mode: !autoEnabled },
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveAutoPolicy() {
    if (!config) {
      return;
    }
    setBusy(true);
    try {
      await onSaveConfig(config._revision, {
        governance: {
          auto_policy: {
            max_auto_per_run: Number(maxAutoPerRun),
            max_auto_per_minute: Number(maxAutoPerMinute),
          },
        },
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveRules() {
    if (!config) {
      return;
    }
    const normalized = rules.map((rule) => ({
      ...rule,
      approval_tools: Array.from(new Set([...(rule.approval_tools ?? []), "bash"])),
    }));
    const matches = normalized.map((rule) => String(rule.match || "default"));
    if (new Set(matches).size !== matches.length || matches.some((item) => item.endsWith(":"))) {
      onNotice("规则匹配标识不能为空或重复。", true);
      return;
    }
    setBusy(true);
    try {
      await onSaveConfig(config._revision, {
        governance: { rules: normalized },
      });
    } finally {
      setBusy(false);
    }
  }

  function handleAddRule() {
    const created: PolicyRuleConfig = {
      match: "default",
      allowed_tools: ["read", "glob", "grep"],
      approval_tools: ["bash"],
      max_turns: 24,
      max_tokens: 32000,
      rate_per_minute: 12,
      allow_task_spawn: true,
      knowledge_scopes: [],
    };
    setRules((prev) => [...prev, created]);
    setSelectedIndex(rules.length);
  }

  function handleDeleteRule() {
    if (selectedIndex < 0) {
      return;
    }
    setRules((prev) => prev.filter((_, idx) => idx !== selectedIndex));
    setSelectedIndex(-1);
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>工具与权限</h2>
          <p>以权限矩阵统一管理会话、用户与群聊的工具范围；启动 shell 默认始终要求人工审批。</p>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <div>
              <h3>Auto 自动权限</h3>
              <p className="muted-text" style={{ margin: "2px 0 0", fontSize: 12 }}>
                开启后，本地工作区的精确 <code>pwd</code>、<code>ls</code>、<code>dir</code> 查询由内置只读工具完成。
              </p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={autoEnabled}
              aria-label={autoEnabled ? "关闭 Auto" : "开启 Auto"}
              className={`toggle-switch${autoEnabled ? " is-on" : ""}`}
              disabled={busy}
              onClick={() => void handleToggleAuto()}
            >
              <span className="toggle-knob" />
            </button>
          </div>

          <div className="pref-grid">
            <label className="field">
              <span className="field-label">每次运行最多自动放行</span>
              <input
                type="number"
                min={1}
                className="input"
                value={maxAutoPerRun}
                onChange={(event) => setMaxAutoPerRun(Number(event.target.value))}
              />
            </label>
            <label className="field">
              <span className="field-label">全服务每分钟最多自动放行</span>
              <input
                type="number"
                min={1}
                className="input"
                value={maxAutoPerMinute}
                onChange={(event) => setMaxAutoPerMinute(Number(event.target.value))}
              />
            </label>
          </div>
          <div className="action-row">
            <button
              type="button"
              className="btn btn-sm"
              disabled={busy}
              onClick={() => void handleSaveAutoPolicy()}
            >
              保存自动模式额度
            </button>
            <span className="muted-text" style={{ fontSize: 12 }}>
              当前状态：{autoEnabled ? "已开启" : "已关闭"}
            </span>
          </div>
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>权限规则矩阵（{rules.length}）</h3>
            <div className="action-row">
              <button type="button" className="btn btn-sm" onClick={handleAddRule}>
                新增规则
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={selectedIndex < 0}
                onClick={handleDeleteRule}
              >
                删除选中规则
              </button>
            </div>
          </div>

          {rules.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              还没有规则。
            </p>
          ) : (
            <div className="matrix-scroll">
              <table className="matrix-table">
                <thead>
                  <tr>
                    <th>规则匹配</th>
                    {TOOL_NAMES.map((tool) => (
                      <th key={tool} style={{ textAlign: "center" }}>
                        {tool}
                      </th>
                    ))}
                    <th>任务</th>
                    <th>限额</th>
                  </tr>
                </thead>
                <tbody>
                  {rules.map((rule, index) => {
                    const allowed = new Set(rule.allowed_tools ?? []);
                    const isSelected = selectedIndex === index;
                    return (
                      <tr
                        key={`${rule.match}-${index}`}
                        className={isSelected ? "is-selected" : ""}
                        tabIndex={0}
                        onClick={() => setSelectedIndex(index)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            setSelectedIndex(index);
                          }
                        }}
                      >
                        <td className="matrix-mono">{rule.match || "default"}</td>
                        {TOOL_NAMES.map((tool) => (
                          <td key={tool} style={{ textAlign: "center" }}>
                            {allowed.has(tool) ? (tool === "bash" ? "审" : "✓") : "—"}
                          </td>
                        ))}
                        <td>{rule.allow_task_spawn !== false ? "允许" : "禁止"}</td>
                        <td className="matrix-mono">
                          {rule.max_turns ?? 24}轮 / {rule.rate_per_minute ?? 12}分
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {selectedRule ? (() => {
            const { scope, identifier } = splitRuleMatch(selectedRule.match || "default");
            return (
              <div className="rule-editor-box">
                <div className="pref-grid">
                  <label className="field">
                    <span className="field-label">匹配范围</span>
                    <select
                      className="select"
                      value={scope}
                      onChange={(event) => {
                        const nextScope = event.target.value;
                        const nextMatch =
                          nextScope === "default" || nextScope === "session:local"
                            ? nextScope
                            : `${nextScope}:${identifier}`;
                        updateSelectedRule((current) => ({ ...current, match: nextMatch }));
                      }}
                    >
                      {SCOPE_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>
                          {option.label}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="field">
                    <span className="field-label">匹配标识</span>
                    <input
                      className="input"
                      disabled={scope === "default" || scope === "session:local"}
                      placeholder="用户 / 群 / 会话标识；默认与本地留空"
                      value={identifier}
                      onChange={(event) => {
                        const nextIdent = event.target.value.trim();
                        updateSelectedRule((current) => ({
                          ...current,
                          match: `${scope}:${nextIdent}`,
                        }));
                      }}
                    />
                  </label>
                </div>

                <div>
                  <div className="field-label" style={{ marginBottom: 6 }}>
                    允许的工具
                  </div>
                  <div className="action-row" style={{ gap: 14 }}>
                    {TOOL_NAMES.map((tool) => {
                      const checked = (selectedRule.allowed_tools ?? []).includes(tool);
                      return (
                        <label key={tool} className="checkbox-row">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={(event) => {
                              const nextChecked = event.target.checked;
                              updateSelectedRule((current) => {
                                const set = new Set(current.allowed_tools ?? []);
                                if (nextChecked) {
                                  set.add(tool);
                                } else {
                                  set.delete(tool);
                                }
                                return {
                                  ...current,
                                  allowed_tools: TOOL_NAMES.filter((name) => set.has(name)),
                                };
                              });
                            }}
                          />
                          <span style={{ fontFamily: "var(--font-mono)", fontSize: 12.5 }}>
                            {tool}
                          </span>
                        </label>
                      );
                    })}
                  </div>
                </div>

                <div className="pref-grid">
                  <label className="field">
                    <span className="field-label">最大轮数</span>
                    <input
                      type="number"
                      min={1}
                      className="input"
                      value={selectedRule.max_turns ?? 24}
                      onChange={(event) =>
                        updateSelectedRule((current) => ({
                          ...current,
                          max_turns: Number(event.target.value),
                        }))
                      }
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">最大 Token</span>
                    <input
                      type="number"
                      min={1}
                      className="input"
                      value={selectedRule.max_tokens ?? 32000}
                      onChange={(event) =>
                        updateSelectedRule((current) => ({
                          ...current,
                          max_tokens: Number(event.target.value),
                        }))
                      }
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">每分钟消息数</span>
                    <input
                      type="number"
                      min={0}
                      className="input"
                      value={selectedRule.rate_per_minute ?? 12}
                      onChange={(event) =>
                        updateSelectedRule((current) => ({
                          ...current,
                          rate_per_minute: Number(event.target.value),
                        }))
                      }
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">知识域（逗号分隔）</span>
                    <input
                      className="input"
                      placeholder="留空不额外授权"
                      value={(selectedRule.knowledge_scopes ?? []).join(",")}
                      onChange={(event) =>
                        updateSelectedRule((current) => ({
                          ...current,
                          knowledge_scopes: event.target.value.split(/[,，\s]+/).filter(Boolean),
                        }))
                      }
                    />
                  </label>
                </div>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={selectedRule.allow_task_spawn !== false}
                    onChange={(event) =>
                      updateSelectedRule((current) => ({
                        ...current,
                        allow_task_spawn: event.target.checked,
                      }))
                    }
                  />
                  <span>允许创建后台任务</span>
                </label>

                <div className="action-row">
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={busy}
                    onClick={() => void handleSaveRules()}
                  >
                    保存规则
                  </button>
                </div>
              </div>
            );
          })() : null}
        </section>
      </div>
    </div>
  );
}
