import { useLayoutEffect, useRef, useState, type CSSProperties, type FocusEvent } from "react";
import type { News } from "@/api/schemas";
import { timeAgo } from "@/lib/format";
import { externalLinkProps } from "@/lib/openExternal";
import { useSettings } from "@/settings";
import { useMediaQuery } from "@/shell/useMediaQuery";
import { Chip, Tooltip } from "@/ui";
import { useNow } from "../clock";
import type { WidgetProps } from "../types";
import styles from "./News.module.css";

type Headline = News["headlines"][number];

/** The marquee's speed (the brief: about 60 px/s). */
export const MARQUEE_PX_PER_SECOND = 60;
/** A floor, so a very short list does not whip past. */
const MIN_DURATION_S = 12;

/** Seconds for the track to travel one copy's width at 60 px/s (never under the floor, 0 width included). */
export function marqueeDuration(copyWidthPx: number): number {
  return Math.max(MIN_DURATION_S, copyWidthPx / MARQUEE_PX_PER_SECOND);
}

/** The horizontal offset (px, positive = scrolled right) a `matrix(a, b, c, d, tx, ty)` transform represents. */
export function scrollOffsetFromTransform(transform: string): number {
  const match = /^matrix\(([^)]*)\)$/.exec(transform.trim());
  const tx = match?.[1] === undefined ? Number.NaN : Number(match[1].split(",")[4]);
  return Number.isFinite(tx) ? Math.max(0, -tx) : 0;
}

/** A scroll offset as a fraction of one copy's width, wrapped into [0, 1) (0 for an unmeasured copy). */
export function loopFraction(scrollLeft: number, copyWidthPx: number): number {
  if (!(copyWidthPx > 0) || !Number.isFinite(scrollLeft)) return 0;
  const fraction = (scrollLeft / copyWidthPx) % 1;
  return fraction < 0 ? fraction + 1 : fraction;
}

/** "BBC_WORLD" → "BBC WORLD". */
export const sourceLabel = (source: string): string => source.replaceAll("_", " ").trim();

function AgeText({ publishedAt }: { publishedAt: string }) {
  return <>{timeAgo(publishedAt, useNow())}</>;
}

/** One headline: a link (or plain text without a link) and, in the live copy only, the age in a tooltip. */
function HeadlineItem({ headline, live }: { headline: Headline; live: boolean }) {
  const link = externalLinkProps(headline.link);
  const text = headline.title;
  if (link === null) return <span className={styles["headline"]}>{text}</span>;
  const anchor = (
    <a {...link} className={styles["headline"]} {...(live ? {} : { tabIndex: -1 })}>
      {text}
    </a>
  );
  if (!live || headline.published_at === null) return anchor;
  return <Tooltip content={<AgeText publishedAt={headline.published_at} />}>{anchor}</Tooltip>;
}

function Copy({ headlines, live }: { headlines: readonly Headline[]; live: boolean }) {
  return headlines.map((headline, index) => (
    <span className={styles["item"]} key={`${String(index)}:${headline.title}`}>
      <HeadlineItem headline={headline} live={live} />
      <span className={styles["dot"]} aria-hidden="true" />
    </span>
  ));
}

/**
 * The BBC World ticker: a "BBC WORLD" chip and the headlines in a marquee. The marquee runs a CSS animation (its
 * duration follows the content width) and pauses on hover and keyboard focus. With reduced motion or the "Animations"
 * setting off there is no animation and no copy: a static row you can scroll with the wheel or the keyboard.
 */
export function NewsBody({ source }: WidgetProps<"news">) {
  const { headlines, source: feed } = source.data;
  const animateSetting = useSettings((s) => s.animateNumbers);
  const reduced = useMediaQuery("(prefers-reduced-motion: reduce)");
  const animated = animateSetting && !reduced && headlines.length > 0;

  // Focus or the pause button holds the ticker still and scrollable: a focused off-screen link would otherwise scroll
  // the clipped box and break the seamless loop. Going still keeps the headlines where they are (scrollLeft takes over
  // from the animation's translateX); resuming restarts the animation from the scrolled position (a negative delay).
  const [focused, setFocused] = useState(false);
  const [paused, setPaused] = useState(false);
  const [fraction, setFraction] = useState(0);
  const marqueeRef = useRef<HTMLDivElement>(null);
  const trackRef = useRef<HTMLDivElement>(null);
  const copyRef = useRef<HTMLDivElement>(null);
  const heldAt = useRef(0);
  const wasStill = useRef(false);
  const still = focused || paused;
  /** Remember where the running track is, just before it is held still. */
  const captureOffset = () => {
    if (still || trackRef.current === null) return;
    heldAt.current = scrollOffsetFromTransform(getComputedStyle(trackRef.current).transform);
  };
  const onBlur = (event: FocusEvent<HTMLDivElement>) => {
    if (event.currentTarget.contains(event.relatedTarget)) return;
    setFocused(false);
  };
  useLayoutEffect(() => {
    const marquee = marqueeRef.current;
    if (marquee === null) return;
    if (still) {
      if (!wasStill.current) marquee.scrollLeft = heldAt.current;
      if (focused) {
        const active = document.activeElement;
        // jsdom has no scrollIntoView
        if (active !== null && typeof active.scrollIntoView === "function")
          active.scrollIntoView({ inline: "nearest", block: "nearest" });
      }
    } else if (wasStill.current) {
      setFraction(loopFraction(marquee.scrollLeft, copyRef.current?.offsetWidth ?? 0));
      marquee.scrollLeft = 0;
    }
    wasStill.current = still;
  }, [still, focused]);

  const contentKey = headlines.map((h) => h.title).join("\n");
  const [duration, setDuration] = useState(MIN_DURATION_S);
  useLayoutEffect(() => {
    const element = copyRef.current;
    if (element === null) return;
    const measure = () => {
      setDuration(marqueeDuration(element.offsetWidth));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => {
      observer.disconnect();
    };
  }, [animated, contentKey]);

  return (
    <div className={styles["ticker"]}>
      <Chip className={styles["chip"] ?? ""}>{sourceLabel(feed)}</Chip>
      {headlines.length === 0 ? (
        <p className={styles["empty"]}>No headlines right now</p>
      ) : animated ? (
        <>
          <div
            ref={marqueeRef}
            className={`${styles["marquee"] ?? ""} ${still ? (styles["still"] ?? "") : ""}`}
            role="group"
            aria-label="Headlines"
            onFocus={() => {
              captureOffset();
              setFocused(true);
            }}
            onBlur={onBlur}
          >
            <div
              ref={trackRef}
              className={styles["track"]}
              style={
                {
                  "--marquee-duration": `${String(duration)}s`,
                  animationDelay: `${String(-fraction * duration)}s`,
                } as CSSProperties
              }
            >
              <div className={styles["copy"]} ref={copyRef}>
                <Copy headlines={headlines} live />
              </div>
              <div className={styles["copy"]} aria-hidden="true" inert data-testid="marquee-copy">
                <Copy headlines={headlines} live={false} />
              </div>
            </div>
          </div>
          {/* WCAG 2.2.2: a lasting way to stop moving content, not only while hovered or focused. */}
          <button
            type="button"
            className={styles["pause"]}
            aria-pressed={paused}
            onClick={() => {
              captureOffset();
              setPaused((value) => !value);
            }}
          >
            {paused ? "Play" : "Pause"}
          </button>
        </>
      ) : (
        // A scroll box must be keyboard-scrollable (WCAG 2.1.1), even when no headline has a link to focus.
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        <div className={styles["static"]} role="group" aria-label="Headlines" tabIndex={0}>
          <div className={styles["copy"]}>
            <Copy headlines={headlines} live />
          </div>
        </div>
      )}
    </div>
  );
}
