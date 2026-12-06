import { createContext, useContext, useLayoutEffect, useSyncExternalStore, type ReactNode } from "react";
import type { AccentName, DensityName, ThemeName } from "./tokens";

export type ThemeSetting = ThemeName | "system";

const QUERY = "(prefers-color-scheme: light)";

function subscribe(onChange: () => void): () => void {
  if (typeof window.matchMedia !== "function") return () => undefined;
  const list = window.matchMedia(QUERY);
  list.addEventListener("change", onChange);
  return () => {
    list.removeEventListener("change", onChange);
  };
}

function systemTheme(): ThemeName {
  if (typeof window.matchMedia !== "function") return "dark";
  return window.matchMedia(QUERY).matches ? "light" : "dark";
}

const ResolvedThemeContext = createContext<ThemeName>("dark");

/** The theme actually in force: "system" is resolved to dark or light. */
export function useResolvedTheme(): ThemeName {
  return useContext(ResolvedThemeContext);
}

interface ThemeProviderProps {
  theme: ThemeSetting;
  accent: AccentName;
  density: DensityName;
  children: ReactNode;
}

/**
 * Puts the settings on <html> as data attributes (tokens.css does the rest). It keeps no state of its own: the
 * settings store owns the values. "system" follows prefers-color-scheme for as long as the page is open.
 */
export function ThemeProvider({ theme, accent, density, children }: ThemeProviderProps) {
  const system = useSyncExternalStore(subscribe, systemTheme, () => "dark" as const);
  const resolved = theme === "system" ? system : theme;

  useLayoutEffect(() => {
    const root = document.documentElement;
    root.dataset["theme"] = resolved;
    root.dataset["accent"] = accent;
    root.dataset["density"] = density;
  }, [resolved, accent, density]);

  return <ResolvedThemeContext value={resolved}>{children}</ResolvedThemeContext>;
}
