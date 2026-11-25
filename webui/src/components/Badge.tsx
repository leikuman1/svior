import { humanStateLabel, stateBadgeVariant } from "../utils/format";

interface BadgeProps {
  state?: unknown;
  label?: string;
  variant?: "ok" | "warn" | "error" | "active" | "default";
}

export function Badge({ state, label, variant }: BadgeProps) {
  const resolvedVariant = variant ?? stateBadgeVariant(state);
  const text = label ?? humanStateLabel(state);
  const variantClass = resolvedVariant === "default" ? "" : ` badge-${resolvedVariant}`;
  return <span className={`badge${variantClass}`}>{text}</span>;
}
