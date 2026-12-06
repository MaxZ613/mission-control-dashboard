import { createContext, useContext, type ReactNode } from "react";
import styles from "./privacy.module.css";

/** V1's three tiers (`main.py` `toggle_privacy_mode`): off, then names masked, then names and dollar amounts masked. */
export type PrivacyLevel = "off" | "semi" | "full";
export const PRIVACY_LEVELS: readonly PrivacyLevel[] = ["off", "semi", "full"];
/** `alias`: a deadline's alias, the name V1 shows at semi: masked at full only. */
export type PrivateKind = "names" | "amounts" | "alias";

/** off → semi → full → off, as the header button and the P key cycle. */
export function nextPrivacy(level: PrivacyLevel): PrivacyLevel {
  return level === "off" ? "semi" : level === "semi" ? "full" : "off";
}

/** `names` are masked at semi and full; `amounts` and `alias` at full only (plan §5.3). */
export function isMasked(kind: PrivateKind, level: PrivacyLevel): boolean {
  return kind === "names" ? level !== "off" : level === "full"; // amounts and aliases: full only
}

const BLOCK = "█";
const MIN_BAR = 4;
const MAX_BAR = 40;
/** The length of the redaction for a text of `length` characters: similar to it, but never a bare 0 and never huge. */
export function redactionLength(length: number): number {
  return Math.min(MAX_BAR, Math.max(MIN_BAR, length));
}

function mask(text: string, masked: boolean): string {
  return masked ? BLOCK.repeat(redactionLength(text.length)) : text;
}

/** A name or symbol for plain-string places (an axis label, a log line): the text, or blocks when masked. */
export function maskName(text: string, level: PrivacyLevel): string {
  return mask(text, isMasked("names", level));
}

/** A dollar amount or price for plain-string places: the text, or blocks when masked (full only). */
export function maskAmount(text: string, level: PrivacyLevel): string {
  return mask(text, isMasked("amounts", level));
}

const PrivacyContext = createContext<PrivacyLevel>("off");

/** Provided by the Panel, so `<Private>` knows the level without every widget passing it down. */
export function PrivacyProvider({ level, children }: { level: PrivacyLevel; children: ReactNode }) {
  return <PrivacyContext value={level}>{children}</PrivacyContext>;
}

export function usePrivacy(): PrivacyLevel {
  return useContext(PrivacyContext);
}

/**
 * Shows `children` (a string) or, when `level` is masked, a redaction bar of a similar width. The real text is then
 * absent from the DOM altogether (no CSS hiding, no `title`, no `aria-label`); the bar's accessible name is "hidden"
 * (or, with `decorative`, it is not exposed at all).
 */
export function Private({
  level,
  children,
  decorative = false,
}: {
  level: PrivateKind;
  children: string;
  /** The bar is `aria-hidden` (no `role="img"`): for a long list where the widget says "hidden" once itself. */
  decorative?: boolean;
}) {
  const privacy = usePrivacy();
  if (!isMasked(level, privacy)) return <>{children}</>;
  return (
    <span
      {...(decorative ? { "aria-hidden": true } : { role: "img", "aria-label": "hidden" })}
      className={styles["bar"]}
      style={{ width: `${String(redactionLength(children.length))}ch` }}
    />
  );
}
