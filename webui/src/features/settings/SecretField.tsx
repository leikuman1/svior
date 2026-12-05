export interface SecretFieldState {
  value: string;
  clear: boolean;
}

export const EMPTY_SECRET: SecretFieldState = { value: "", clear: false };

export function SecretField({
  label,
  configured,
  state,
  onChange,
}: {
  label: string;
  configured: boolean;
  state: SecretFieldState;
  onChange: (next: SecretFieldState) => void;
}) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <label className="field">
        <span className="field-label">{label}</span>
        <input
          type="password"
          autoComplete="new-password"
          className="input"
          disabled={state.clear}
          placeholder={configured ? "已配置，留空保留" : label}
          value={state.value}
          onChange={(event) => onChange({ ...state, value: event.target.value })}
        />
      </label>
      <label className="checkbox-row">
        <input
          type="checkbox"
          checked={state.clear}
          onChange={(event) => onChange({ ...state, clear: event.target.checked })}
        />
        <span className="muted-text">清除已保存的值（环境变量仍可生效）</span>
      </label>
    </div>
  );
}
