/** Crisp monochrome Lucide icons for the native desktop interface. */

import {
  ArrowUp,
  Check,
  CheckSquare,
  ChevronLeft,
  ChevronRight,
  Columns2,
  Copy,
  Cpu,
  Laptop,
  Layers,
  MessageSquare,
  Moon,
  PanelLeft,
  Pencil,
  Plug,
  Plus,
  Search,
  Send,
  Settings,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Sun,
  User,
  Zap,
  type LucideProps,
} from "lucide-react";

type IconProps = Omit<LucideProps, "size"> & { size?: number };

const DEFAULT_STROKE = 1.6;

export function ChatIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <MessageSquare size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function TasksIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <CheckSquare size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function MemoryIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Layers size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function IdentityIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <User size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ShieldIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Shield size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ShieldAlertIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <ShieldAlert size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ShieldCheckIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <ShieldCheck size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ZapIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Zap size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function CheckIcon({ size = 14, strokeWidth = 2, ...props }: IconProps) {
  return <Check size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SettingsIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Settings size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SidebarIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <PanelLeft size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SplitPaneIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Columns2 size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function PlusIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Plus size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function PencilIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Pencil size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SunIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Sun size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function MoonIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Moon size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ArrowUpIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <ArrowUp size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function CopyIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Copy size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SearchIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Search size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function CpuIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Cpu size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function PlugIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Plug size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function LaptopIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Laptop size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function SendIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <Send size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ChevronLeftIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <ChevronLeft size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}

export function ChevronRightIcon({ size = 16, strokeWidth = DEFAULT_STROKE, ...props }: IconProps) {
  return <ChevronRight size={size} strokeWidth={strokeWidth} aria-hidden="true" {...props} />;
}
