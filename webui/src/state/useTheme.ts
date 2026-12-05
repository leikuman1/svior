import { useCallback, useEffect, useRef, useState } from "react";
import { readStorage, writeStorage } from "../utils/storage";

export type ThemePreference = "system" | "light" | "dark";
export type ResolvedTheme = "light" | "dark";

const STORAGE_KEY = "svior.theme";

function getSystemTheme(): ResolvedTheme {
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function resolveTheme(preference: ThemePreference): ResolvedTheme {
  return preference === "system" ? getSystemTheme() : preference;
}

function applyThemeAtomic(next: ResolvedTheme, suppressTransition: boolean): void {
  const root = document.documentElement;
  if (!suppressTransition) {
    root.dataset.theme = next;
    return;
  }
  root.classList.add("theme-switching");
  root.dataset.theme = next;
  // Force synchronous style flush so all elements switch atomically without mid-transition flicker.
  void window.getComputedStyle(root).opacity;
  window.requestAnimationFrame(() => {
    root.classList.remove("theme-switching");
  });
}

export function useTheme(): {
  preference: ThemePreference;
  resolved: ResolvedTheme;
  cycleTheme: () => void;
} {
  const [preference, setPreference] = useState<ThemePreference>(() =>
    readStorage<ThemePreference>(STORAGE_KEY, "system"),
  );
  const [resolved, setResolved] = useState<ResolvedTheme>(() => resolveTheme(preference));
  const mountedRef = useRef(false);

  useEffect(() => {
    const apply = () => {
      const next = resolveTheme(preference);
      setResolved(next);
      applyThemeAtomic(next, mountedRef.current);
      mountedRef.current = true;
    };
    apply();

    if (preference !== "system") {
      return;
    }
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, [preference]);

  const cycleTheme = useCallback(() => {
    setPreference((current) => {
      const currentResolved = resolveTheme(current);
      const next: ThemePreference = currentResolved === "dark" ? "light" : "dark";
      writeStorage(STORAGE_KEY, next);
      return next;
    });
  }, []);

  return { preference, resolved, cycleTheme };
}
