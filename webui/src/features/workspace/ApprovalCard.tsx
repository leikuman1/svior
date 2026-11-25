import { useState } from "react";
import type { ApprovalRecord } from "../../types/api";
import { formatPrettyValue } from "../../utils/format";
import { Badge } from "../../components/Badge";

interface ApprovalCardProps {
  approval: ApprovalRecord;
  sourceSessionId?: string | null;
  onResolve: (approvalId: string, allow: boolean) => Promise<void>;
  onOpenSession?: (sessionId: string) => void;
}

export function ApprovalCard({
  approval,
  sourceSessionId,
  onResolve,
  onOpenSession,
}: ApprovalCardProps) {
  const [busy, setBusy] = useState(false);

  async function handleDecision(allow: boolean) {
    setBusy(true);
    try {
      await onResolve(approval.id, allow);
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="work-card is-approval">
      <div className="work-card-head">
        <span className="work-card-kicker">需要你的决定</span>
        <Badge state="waiting_approval" />
      </div>

      <h3 className="work-card-title">{approval.summary || "工具执行请求"}</h3>

      <details className="disclosure">
        <summary>查看完整请求</summary>
        <div className="disclosure-body">
          <pre className="raw-pre">{formatPrettyValue(approval.detail ?? approval)}</pre>
        </div>
      </details>

      <div className="work-card-actions">
        <button
          type="button"
          className="btn btn-primary btn-sm"
          disabled={busy}
          onClick={() => void handleDecision(true)}
        >
          允许执行
        </button>
        <button
          type="button"
          className="btn btn-sm"
          disabled={busy}
          onClick={() => void handleDecision(false)}
        >
          拒绝
        </button>
        {sourceSessionId && onOpenSession ? (
          <button
            type="button"
            className="text-link-btn"
            onClick={() => onOpenSession(sourceSessionId)}
          >
            打开来源会话
          </button>
        ) : null}
      </div>
    </article>
  );
}
