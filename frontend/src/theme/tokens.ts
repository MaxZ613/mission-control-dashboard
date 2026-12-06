/** The same values as tokens.css, typed, for SVG code that needs them in JavaScript. A test keeps the two in step. */

export const THEMES = ["dark", "light"] as const;
export type ThemeName = (typeof THEMES)[number];
export const ACCENTS = ["cyan", "violet", "emerald", "amber"] as const;
export type AccentName = (typeof ACCENTS)[number];
export const DENSITIES = ["comfortable", "compact"] as const;
export type DensityName = (typeof DENSITIES)[number];

/** Media queries cannot use CSS variables, so the breakpoints live here and in a comment in tokens.css. */
export const breakpoints = { narrow: 1100, phone: 720 } as const;

/** The grid's row unit in px (stage 2 plan D6): widgets declare their height in these rows. The gap between cards is the density's `--gap`. */
export const gridRowHeight: Record<DensityName, number> = { comfortable: 80, compact: 64 };

export interface ThemeColors {
  bg: string;
  glow: string;
  side: string;
  card: string;
  cardBorder: string;
  shadow: string;
  text: string;
  muted: string;
  track: string;
  hover: string;
  accent2: string;
  amber: string;
  red: string;
  green: string;
  /** 5.2 BG: the (dashed, blue) ring of an idle run whose background test run is still going. */
  bgTests: string;
  /** 5.2 BG: the ring of an idle run with other background work (a neutral stronger than muted). */
  ringNeutral: string;
  knob: string;
  chipAlpha: string;
}

export const themeColors: Record<ThemeName, ThemeColors> = {
  dark: {
    bg: "#07090d",
    glow: "radial-gradient(1200px 600px at 10% -10%, rgba(34, 211, 238, 0.1), transparent 60%), radial-gradient(900px 500px at 100% 0%, rgba(129, 140, 248, 0.1), transparent 60%)",
    side: "rgba(255, 255, 255, 0.025)",
    card: "rgba(255, 255, 255, 0.035)",
    cardBorder: "rgba(255, 255, 255, 0.08)",
    shadow: "0 1px 0 rgba(255, 255, 255, 0.04) inset",
    text: "#e8edf2",
    muted: "#8d99a6",
    track: "rgba(255, 255, 255, 0.08)",
    hover: "rgba(255, 255, 255, 0.05)",
    accent2: "#818cf8",
    amber: "#fbbf24",
    red: "#fb7185",
    green: "#34d399",
    bgTests: "#60a5fa",
    ringNeutral: "#b8c2cd",
    knob: "#ffffff",
    chipAlpha: "12%",
  },
  light: {
    bg: "#eef2f6",
    glow: "radial-gradient(1200px 600px at 10% -10%, rgba(8, 145, 178, 0.1), transparent 60%), radial-gradient(900px 500px at 100% 0%, rgba(99, 102, 241, 0.1), transparent 60%)",
    side: "rgba(255, 255, 255, 0.6)",
    card: "#ffffff",
    cardBorder: "rgba(15, 23, 42, 0.07)",
    shadow: "0 1px 2px rgba(15, 23, 42, 0.04), 0 8px 24px rgba(15, 23, 42, 0.06)",
    text: "#0f172a",
    muted: "#5b6675",
    track: "rgba(15, 23, 42, 0.08)",
    hover: "rgba(15, 23, 42, 0.04)",
    accent2: "#6366f1",
    amber: "#b45309",
    red: "#e11d48",
    green: "#047857",
    bgTests: "#1d4ed8",
    ringNeutral: "#475569",
    knob: "#ffffff",
    chipAlpha: "10%",
  },
};

export interface AccentColors {
  accent: string;
  chipText: string;
  /** Text on a filled accent button. */
  onAccent: string;
}

export const accentColors: Record<ThemeName, Record<AccentName, AccentColors>> = {
  dark: {
    cyan: { accent: "#22d3ee", chipText: "#67e8f9", onAccent: "#04121a" },
    violet: { accent: "#a78bfa", chipText: "#c4b5fd", onAccent: "#04121a" },
    emerald: { accent: "#34d399", chipText: "#6ee7b7", onAccent: "#04121a" },
    amber: { accent: "#f59e0b", chipText: "#fcd34d", onAccent: "#04121a" },
  },
  light: {
    cyan: { accent: "#0891b2", chipText: "#0e7490", onAccent: "#04121a" },
    violet: { accent: "#7c3aed", chipText: "#6d28d9", onAccent: "#ffffff" },
    emerald: { accent: "#047857", chipText: "#047857", onAccent: "#ffffff" },
    amber: { accent: "#b45309", chipText: "#92400e", onAccent: "#ffffff" },
  },
};

export interface DensityValues {
  radiusCard: string;
  padCard: string;
  gap: string;
  fsBase: string;
}

export const densityValues: Record<DensityName, DensityValues> = {
  comfortable: { radiusCard: "20px", padCard: "20px 22px", gap: "20px", fsBase: "15px" },
  compact: { radiusCard: "16px", padCard: "14px 16px", gap: "14px", fsBase: "14px" },
};

/** Fixed (theme-independent) tokens, as written in tokens.css under :root. */
export const fixedTokens = {
  fsTitle: "20px",
  fsClock: "34px",
  fsPanel: "14px",
  fsMeta: "12px",
  fsBody: "14px",
  fsSecondary: "12px",
  fsBig: "44px",
  fsPrice: "18px",
  fsGauge: "28px",
  fsRing: "19px",
  fsLog: "13px",
  fsButton: "13px",
  radiusNav: "12px",
  radiusSeg: "10px",
  radiusChip: "8px",
  radiusPill: "999px",
  target: "44px",
  segHeight: "40px",
  swatch: "36px",
  toggleW: "48px",
  toggleH: "28px",
  sidebarW: "248px",
  pageMax: "2400px",
  pagePad: "32px",
} as const;
