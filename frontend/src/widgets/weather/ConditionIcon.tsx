import type { ReactNode } from "react";
import type { ConditionKind } from "./conditions";

const CLOUD_TOP = "M7 14a4 4 0 0 1-.6-7.96A5.5 5.5 0 0 1 17 5.5a4.25 4.25 0 0 1 0 8.5Z";

const SHAPES: Record<ConditionKind, ReactNode> = {
  clear: (
    <>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
    </>
  ),
  partly: (
    <>
      <circle cx="8" cy="8" r="3" />
      <path d="M8 2v1M2 8h1M3.8 3.8l.7.7M12.2 3.8l-.7.7" />
      <path d="M9 20a3.5 3.5 0 0 1-.5-6.96A5 5 0 0 1 18 14a3 3 0 0 1 0 6Z" />
    </>
  ),
  cloudy: <path d="M7 18a4 4 0 0 1-.6-7.96A5.5 5.5 0 0 1 17 9.5a4.25 4.25 0 0 1 0 8.5Z" />,
  rain: (
    <>
      <path d={CLOUD_TOP} />
      <path d="M8 17l-1 3M12 17l-1 3M16 17l-1 3" />
    </>
  ),
  snow: (
    <>
      <path d={CLOUD_TOP} />
      <path d="M8 18v.01M12 20v.01M16 18v.01M10 21v.01M14 17v.01" />
    </>
  ),
  thunder: (
    <>
      <path d={CLOUD_TOP} />
      <path d="M12 13l-2.5 4h3L11 21" />
    </>
  ),
  fog: (
    <>
      <path d="M7 12a4 4 0 0 1-.6-7.96A5.5 5.5 0 0 1 17 3.5a4.25 4.25 0 0 1 0 8.5Z" />
      <path d="M4 16h16M6 20h12" />
    </>
  ),
  unknown: (
    <>
      <circle cx="12" cy="12" r="9" />
      <path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 .9-1 1.7M12 17v.01" />
    </>
  ),
};

/** An inline stroke icon for a weather condition; decorative (the condition text is shown beside it). */
export function ConditionIcon({ kind, size = 56 }: { kind: ConditionKind; size?: number }) {
  return (
    <svg
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="none"
      stroke="var(--accent)"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      data-kind={kind}
    >
      {SHAPES[kind]}
    </svg>
  );
}
