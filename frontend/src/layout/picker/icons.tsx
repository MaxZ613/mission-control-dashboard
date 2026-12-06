import type { ReactNode } from "react";

/** The colour each shipped widget's icon wears (tokens only, so both themes work); any other widget gets the accent. */
const TONES: Record<string, string> = {
  system: "var(--accent)",
  weather: "var(--amber)",
  markets: "var(--green)",
  deadlines: "var(--red)",
  hn: "var(--amber)",
  log: "var(--accent2)",
  news: "var(--accent)",
  "quick-launch": "var(--green)", // C8
  "ai-spend": "var(--amber)", // C8
  "overnight-report": "var(--accent2)", // C8
};

export const toneOf = (widget: string): string => TONES[widget] ?? "var(--accent)";

const PATHS: Record<string, ReactNode> = {
  system: <path d="M4 18V9M10 18V5M16 18v-7M21 18H3" />,
  weather: <path d="M7 18a4 4 0 0 1-.5-8A5.5 5.5 0 0 1 17 8.5a4.8 4.8 0 0 1 0 9.5z" />,
  markets: <path d="M3 17l5-5 4 3 8-9M15 6h5v5" />,
  deadlines: (
    <>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 7v5l3 2" />
    </>
  ),
  hn: <path d="M5 4l7 9 7-9M12 13v7" />,
  log: <path d="M5 6h14M5 11h14M5 16h9" />,
  news: <path d="M4 5h13v14H6a2 2 0 0 1-2-2zM17 9h3v8a2 2 0 0 1-2 2M8 9h5M8 13h5" />,
  "quick-launch": <path d="M8 5l11 7-11 7z" />, // C8: a play button
  "ai-spend": (
    <path d="M12 3v18M16.5 7.5c-.8-1.2-2.4-2-4.5-2-2.5 0-4 1.3-4 3s1.6 2.5 4 3 4 1.4 4 3.2-1.6 3.3-4 3.3c-2.2 0-3.9-.9-4.7-2.3" />
  ), // C8: a dollar sign
  "overnight-report": <path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z" />, // C8: a moon
};

/** A line icon for a widget (a plain four-square one for a widget this file does not know). */
export function WidgetIcon({ widget }: { widget: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      width="22"
      height="22"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {PATHS[widget] ?? <path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z" />}
    </svg>
  );
}

/** The widget's default size drawn on the 12-column strip: the footprint it will take in a layout. Static, no data. */
export function Footprint({ w, h }: { w: number; h: number }) {
  const rows = Math.min(h, 8);
  const width = Math.min(w, 12);
  return (
    <svg viewBox={`0 0 12 ${String(rows)}`} width="72" height={String((72 / 12) * rows)} aria-hidden="true">
      <rect x="0" y="0" width="12" height={rows} rx="0.5" fill="var(--card-border)" opacity="0.5" />
      <rect x="0.5" y="0.5" width={width - 1} height={rows - 1} rx="0.6" fill="currentColor" opacity="0.85" />
    </svg>
  );
}
