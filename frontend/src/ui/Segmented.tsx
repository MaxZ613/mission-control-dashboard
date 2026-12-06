import * as ToggleGroup from "@radix-ui/react-toggle-group";
import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { useGlideEnabled } from "@/charts/AnimatedNumber";
import { arrowChoice } from "./arrowSelect";
import styles from "./Segmented.module.css";

export interface SegmentedOption<T extends string> {
  value: T;
  label: string;
}

interface SegmentedProps<T extends string> {
  /** The group's accessible name. */
  label: string;
  options: readonly SegmentedOption<T>[];
  value: T;
  onValueChange: (value: T) => void;
  disabled?: boolean;
}

interface Box {
  left: number;
  top: number;
  width: number;
  height: number;
}

const SLIDE = "200ms ease-out";

/**
 * A single-choice segmented control (Radix ToggleGroup). Like a radio group, the arrow keys (and Home / End) move the
 * focus and choose in one step; Tab enters at the chosen segment. One segment is always chosen: clicking the chosen one
 * again does nothing.
 *
 * The chosen segment's highlight is one decorative element that slides to the chosen segment (measured from its
 * offset box, so labels of any width work; re-measured on resize). It appears in place on first render and moves
 * instantly when the Animations setting is off or the system asks for reduced motion.
 */
export function Segmented<T extends string>({
  label,
  options,
  value,
  onValueChange,
  disabled,
}: SegmentedProps<T>) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [box, setBox] = useState<Box | null>(null);
  // False until the first measurement has been committed, so the indicator is placed without sliding from the origin.
  const [ready, setReady] = useState(false);
  const glide = useGlideEnabled();

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (root === null) return;
    const measure = () => {
      const chosen = Array.from(root.querySelectorAll<HTMLElement>('[role="radio"]')).find(
        (item) => item.dataset["state"] === "on",
      );
      const next: Box | null = chosen
        ? {
            left: chosen.offsetLeft,
            top: chosen.offsetTop,
            width: chosen.offsetWidth,
            height: chosen.offsetHeight,
          }
        : null;
      setBox((prev) =>
        prev?.left === next?.left &&
        prev?.top === next?.top &&
        prev?.width === next?.width &&
        prev?.height === next?.height
          ? prev
          : next,
      );
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(root);
    return () => {
      observer.disconnect();
    };
  }, [value, options]);

  // Arm the slide one frame after the first placement, so the indicator appears in place instead of gliding in.
  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      setReady(true);
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, []);

  const style: CSSProperties | undefined = box
    ? {
        width: box.width,
        height: box.height,
        top: box.top,
        transform: `translateX(${String(box.left)}px)`,
        transition: ready && glide ? `transform ${SLIDE}, width ${SLIDE}` : "none",
      }
    : undefined;

  return (
    <ToggleGroup.Root
      ref={rootRef}
      type="single"
      aria-label={label}
      value={value}
      disabled={disabled}
      data-disabled={disabled ? "" : undefined}
      onValueChange={(next) => {
        const chosen = options.find((option) => option.value === next);
        if (chosen) onValueChange(chosen.value);
      }}
      className={styles["seg-group"]}
    >
      {box && (
        <span aria-hidden="true" data-testid="seg-indicator" className={styles["indicator"]} style={style} />
      )}
      {options.map((option, index) => (
        <ToggleGroup.Item
          key={option.value}
          value={option.value}
          className={styles["seg"]}
          onKeyDown={(event) => {
            const chosen = arrowChoice(event, index, options);
            if (chosen !== undefined) onValueChange(chosen.value);
          }}
        >
          {option.label}
        </ToggleGroup.Item>
      ))}
    </ToggleGroup.Root>
  );
}
