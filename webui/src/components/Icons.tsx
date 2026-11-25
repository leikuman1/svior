/** Crisp 16px monochrome stroke icons for the native desktop interface. */

import type { SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

function SvgIcon({ size = 16, children, ...rest }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...rest}
    >
      {children}
    </svg>
  );
}

export function ChatIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M2.5 3.5h11a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H6.5l-3 2.5V11.5h-1a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1Z" />
    </SvgIcon>
  );
}

export function TasksIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <rect x="2.5" y="2.5" width="11" height="11" rx="2" />
      <path d="M5.5 8.2 7.2 9.8 10.7 6.2" />
    </SvgIcon>
  );
}

export function MemoryIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M8 2.2 13.2 5.2 8 8.2 2.8 5.2 8 2.2Z" />
      <path d="M2.8 8.2 8 11.2 13.2 8.2" />
      <path d="M2.8 11 8 14 13.2 11" />
    </SvgIcon>
  );
}

export function IdentityIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <circle cx="8" cy="5.5" r="2.5" />
      <path d="M3 13.2c.8-2.3 2.6-3.4 5-3.4s4.2 1.1 5 3.4" />
    </SvgIcon>
  );
}

export function CompassIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <circle cx="8" cy="8" r="5.8" />
      <path d="m10.4 5.6-1.4 3.4-3.4 1.4 1.4-3.4 3.4-1.4Z" />
    </SvgIcon>
  );
}

export function ShieldIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M8 2.2 13 4.2v3.7c0 3-2.1 5-5 6-2.9-1-5-3-5-6V4.2l5-2Z" />
    </SvgIcon>
  );
}

export function SettingsIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <circle cx="8" cy="8" r="2.2" />
      <path d="M8 2v1.6M8 12.4V14M2 8h1.6M12.4 8H14M3.8 3.8l1.1 1.1M11.1 11.1l1.1 1.1M12.2 3.8l-1.1 1.1M4.9 11.1l-1.1 1.1" />
    </SvgIcon>
  );
}

export function SidebarIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
      <path d="M6 2.5v11" />
    </SvgIcon>
  );
}

export function SplitPaneIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
      <path d="M10 2.5v11" />
    </SvgIcon>
  );
}

export function PlusIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M8 3.2v9.6M3.2 8h9.6" />
    </SvgIcon>
  );
}

export function PencilIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M11.2 2.6 13.4 4.8 5.4 12.8H3.2v-2.2l8-8Z" />
    </SvgIcon>
  );
}

export function SunIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <circle cx="8" cy="8" r="2.6" />
      <path d="M8 1.8v1.4M8 12.8v1.4M1.8 8h1.4M12.8 8h1.4M3.6 3.6l1 1M11.4 11.4l1 1M12.4 3.6l-1 1M4.6 11.4l-1 1" />
    </SvgIcon>
  );
}

export function MoonIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M12.5 9.8A5.2 5.2 0 0 1 6.2 3.5a5.5 5.5 0 1 0 6.3 6.3Z" />
    </SvgIcon>
  );
}

export function ArrowUpIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <path d="M8 12.5V3.5M4.2 7.2 8 3.5l3.8 3.7" />
    </SvgIcon>
  );
}

export function CopyIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <rect x="5.5" y="5.5" width="8" height="8" rx="1.2" />
      <path d="M10.5 5.5V3.7a1.2 1.2 0 0 0-1.2-1.2H3.7a1.2 1.2 0 0 0-1.2 1.2v5.6a1.2 1.2 0 0 0 1.2 1.2h1.8" />
    </SvgIcon>
  );
}

export function SearchIcon(props: IconProps) {
  return (
    <SvgIcon {...props}>
      <circle cx="7.2" cy="7.2" r="4.5" />
      <path d="m10.8 10.8 2.9 2.9" />
    </SvgIcon>
  );
}
