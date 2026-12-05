import { Badge } from "../../components/Badge";

interface PanelSaveBarProps {
  isDirty: boolean;
  saving: boolean;
  revision: number;
  onReset: () => void;
  onSave: () => void;
}

export function PanelSaveBar({
  isDirty,
  saving,
  revision,
  onReset,
  onSave,
}: PanelSaveBarProps) {
  return (
    <div className={`settings-save-bar${isDirty ? " is-dirty" : ""}`}>
      <div className="action-row">
        {isDirty ? (
          <Badge label="有未保存的更改" variant="warn" />
        ) : (
          <span className="muted-text" style={{ fontSize: 12 }}>
            已同步 · rev #{revision}
          </span>
        )}
      </div>
      <div className="action-row">
        {isDirty ? (
          <button
            type="button"
            className="btn btn-sm"
            disabled={saving}
            onClick={onReset}
          >
            放弃更改
          </button>
        ) : null}
        <button
          type="button"
          className="btn btn-primary btn-sm"
          disabled={saving || !isDirty}
          onClick={onSave}
        >
          {saving ? "保存中…" : "保存"}
        </button>
      </div>
    </div>
  );
}
