import { useCallback, useEffect, useState } from "react";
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

export function useTheme(): {
  preference: ThemePreference;
  resolved: ResolvedTheme;
  cycleTheme: () => void;
} {
  const [preference, setPreference] = useState<ThemePreference>(() =>
    readStorage<ThemePreference>(STORAGE_KEY, "system"),
  );
  const [resolved, setResolved] = useState<ResolvedTheme>(() => resolveTheme(preference));

  useEffect(() => {
    const apply = () => {
      const next = resolveTheme(preference);
      setResolved(next);
      document.documentElement.dataset.theme = next;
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
      const next: ThemePreference =
        current === "light" ? "dark" : current === "dark" ? "system" : "light";
      writeStorage(STORAGE_KEY, next);
      return next;
    });
  }, []);

  return { preference, resolved, cycleTheme };
}
