import { useLayoutEffect, useRef, useState } from "react";

/**
 * The width of an element, following it with a ResizeObserver (no timer). Before the first measure (and where there is
 * no layout, as in jsdom) it is `fallback`. Charts use it to widen with their card.
 */
export function useWidth<T extends HTMLElement>(fallback: number) {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el === null) return;
    const apply = () => {
      const w = el.getBoundingClientRect().width;
      if (w > 0) setWidth(Math.round(w));
    };
    apply();
    const observer = new ResizeObserver(apply);
    observer.observe(el);
    return () => {
      observer.disconnect();
    };
  }, []);
  return [ref, width] as const;
}

/**
 * The width and height of an element, followed with a ResizeObserver. A chart that takes the spare height of its card
 * measures a box that grows with `flex` (an absolutely placed chart inside it, so the chart never decides the box's own
 * height). `fallback` is used before the first measure and where there is no layout (jsdom).
 */
export function useSize<T extends HTMLElement>(fallback: { width: number; height: number }) {
  const ref = useRef<T>(null);
  const [size, setSize] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el === null) return;
    const apply = () => {
      const box = el.getBoundingClientRect();
      if (box.width > 0 && box.height > 0)
        setSize((last) => {
          const next = { width: Math.round(box.width), height: Math.round(box.height) };
          return last.width === next.width && last.height === next.height ? last : next;
        });
    };
    apply();
    const observer = new ResizeObserver(apply);
    observer.observe(el);
    return () => {
      observer.disconnect();
    };
  }, []);
  return [ref, size] as const;
}
