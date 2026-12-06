import type { ReactNode } from "react";
import { ThemeProvider } from "@/theme/theme";
import { useSettings } from "./store";

/** F2's ThemeProvider, fed from the settings store: the attributes on <html> follow the settings. */
export function SettingsThemeProvider({ children }: { children: ReactNode }) {
  const theme = useSettings((s) => s.theme);
  const accent = useSettings((s) => s.accent);
  const density = useSettings((s) => s.density);
  return (
    <ThemeProvider theme={theme} accent={accent} density={density}>
      {children}
    </ThemeProvider>
  );
}
