import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { useEffect, useRef, useState } from "react";
import { useSettings } from "@/settings";
import { useMediaQuery } from "@/shell/useMediaQuery";
import { isMasked, Private, usePrivacy, type PrivateKind } from "@/widgets/privacy";

/** How long a glide takes by default (a slower source: Markets, Weather). */
export const GLIDE_MS = 500;
/** For numbers that update every second: a shorter glide, so the next value does not arrive mid-glide (System). */
export const FAST_GLIDE_MS = 200;
const easeOut = (t: number): number => 1 - (1 - t) ** 3;

/**
 * The number to draw now. It glides (requestAnimationFrame, ease-out, ~500 ms) from what is on screen to each new
 * `value`, and shows `value` at once when `enabled` is false, when the value is not finite, and on the first render (no
 * count-up from zero at load). A new value mid-glide starts from the number then displayed; unmounting cancels it.
 */
export function useTweenedNumber(value: number, enabled: boolean, duration: number = GLIDE_MS): number {
  const active = enabled && Number.isFinite(value) && duration > 0; // 0 means no glide
  const [shown, setShown] = useState(value);
  const shownRef = useRef(value);
  // Not gliding: the displayed number is the value (adjusting state while rendering, so no stale frame shows).
  if ((!active || !Number.isFinite(shown)) && !Object.is(shown, value)) setShown(value);
  useEffect(() => {
    if (!active) {
      shownRef.current = value;
      return;
    }
    if (shownRef.current === value) return;
    if (!Number.isFinite(shownRef.current)) {
      shownRef.current = value; // coming back from a value that was not finite: no glide from nothing
      return;
    }
    const from = shownRef.current;
    let startedAt: number | null = null;
    let frame = 0;
    const step = (now: number) => {
      startedAt ??= now;
      const t = Math.min(1, (now - startedAt) / duration);
      const next = t >= 1 ? value : from + (value - from) * easeOut(t);
      shownRef.current = next;
      setShown(next);
      if (t < 1) frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [value, active, duration]);
  return active ? shown : value;
}

/** The glide's switch: the "Animations" setting on and no `prefers-reduced-motion: reduce`. */
export function useGlideEnabled(): boolean {
  const setting = useSettings((s) => s.animateNumbers);
  const reduced = useMediaQuery("(prefers-reduced-motion: reduce)");
  return setting && !reduced;
}

interface AnimatedNumberProps {
  value: number;
  /** The existing formatter, so units and rounding stay as they were. */
  format: (n: number) => string;
  /** Set for a private number: when masked it is a redaction bar and the real number is never rendered, not even mid-glide. */
  mask?: PrivateKind;
  className?: string;
  /** Glide length in ms (default `GLIDE_MS`). */
  duration?: number;
}

/**
 * A number that glides. Assistive tech reads the FINAL value (a visually hidden copy); the moving digits are
 * `aria-hidden`. With `mask`, the glide sits inside the privacy check: a masked value renders `<Private>` only.
 */
export function AnimatedNumber({ value, format, mask, className, duration }: AnimatedNumberProps) {
  const privacy = usePrivacy();
  const masked = mask !== undefined && isMasked(mask, privacy);
  // A masked number shows only a bar, so it does not glide (no frames spent on a value nobody sees).
  const shown = useTweenedNumber(value, useGlideEnabled() && !masked, duration);
  const final = format(value);
  if (masked) return <Private level={mask}>{final}</Private>;
  if (shown === value) return <span className={className}>{final}</span>;
  return (
    <span className={className}>
      <VisuallyHidden>{final}</VisuallyHidden>
      <span aria-hidden="true">{format(shown)}</span>
    </span>
  );
}
