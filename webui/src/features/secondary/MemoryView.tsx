import { useMemo, useState } from "react";
import type { MemoryItem } from "../../types/api";
import { addMemory, revokeMemory } from "../../api/endpoints";
import { Badge } from "../../components/Badge";

interface MemoryViewProps {
  memories: MemoryItem[];
  onRefresh: () => void;
  onNotice: (text: string, isError?: boolean) => void;
}

export function MemoryView({ memories, onRefresh, onNotice }: MemoryViewProps) {
  const [content, setContent] = useState("");
  const [query, setQuery] = useState("");
  const [busyAdd, setBusyAdd] = useState(false);
  const [revokingId, setRevokingId] = useState<string | null>(null);

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    const bounded = memories.slice(0, 200);
    if (!keyword) {
      return bounded;
    }
    return bounded.filter((item) => String(item.content).toLowerCase().includes(keyword));
  }, [memories, query]);

  async function handleAdd() {
    const trimmed = content.trim();
    if (!trimmed) {
      return;
    }
    setBusyAdd(true);
    try {
      await addMemory(trimmed, "preference");
      setContent("");
      onNotice("记忆已保存。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBusyAdd(false);
    }
  }

  async function handleRevoke(memoryId: string) {
    setRevokingId(memoryId);
    try {
      await revokeMemory(memoryId);
      onNotice("记忆已撤销。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setRevokingId(null);
    }
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>记忆</h2>
          <p>管理常驻偏好与自动沉淀的语义记忆；常驻偏好会持续注入后续对话上下文。</p>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>添加记忆</h3>
          </div>
          <label className="field">
            <span className="field-label">偏好或事实内容</span>
            <textarea
              className="textarea"
              placeholder="例如：偏好中文回复，代码注重可读性"
              value={content}
              onChange={(event) => setContent(event.target.value)}
            />
          </label>
          <div className="action-row">
            <button
              type="button"
              className="btn btn-primary"
              disabled={busyAdd || !content.trim()}
              onClick={() => void handleAdd()}
            >
              {busyAdd ? "保存中…" : "添加记忆"}
            </button>
          </div>
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>记忆列表（{filtered.length}）</h3>
          </div>
          <input
            className="input"
            placeholder="在当前列表中过滤…"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {filtered.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              没有匹配的记忆。
            </p>
          ) : (
            <div className="row-list">
              {filtered.map((item) => (
                <div key={item.id} className="row-item">
                  <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
                    <span style={{ overflowWrap: "anywhere" }}>{item.content}</span>
                    {item.layer ? <Badge label={item.layer} /> : null}
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={revokingId === item.id}
                    onClick={() => void handleRevoke(item.id)}
                  >
                    撤销
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
