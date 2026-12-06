import { useEffect, useId, useRef, useState, type ComponentPropsWithRef, type ReactNode } from "react";
import styles from "./Card.module.css";

export interface CardHeader {
  title: ReactNode;
  /** Right-hand text, such as "58 s ago". */
  meta?: ReactNode;
}

interface CardProps extends Omit<ComponentPropsWithRef<"section">, "title"> {
  as?: "section" | "div";
  header?: CardHeader;
  /** Puts everything below the header in a body that scrolls when it does not fit (a card whose height is fixed by the grid). */
  scrollBody?: boolean;
}

/** What the keyboard can reach inside a body: if any of it is there, the body needs no tab stop of its own. */
const FOCUSABLE = [
  "a[href]",
  "area[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "iframe",
  "audio[controls]",
  "video[controls]",
  "summary",
  "[contenteditable]:not([contenteditable='false'])",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

/**
 * wi-k (axe `scrollable-region-focusable`): whether the body scrolls with nothing in it the keyboard can reach, so it
 * must take the focus itself (the arrow keys then scroll it). Measured on the body: a ResizeObserver on the body and its
 * children (the card's height, or the content's, changes) and a MutationObserver on its subtree (content or a control
 * comes or goes; batched into one check per frame, and text changes are left to the ResizeObserver, so a card's 1 s
 * ticking "ago" costs no layout read) re-check it. Only the vertical overflow counts: the body never scrolls sideways
 * (`overflow-x: hidden`). A control that is hidden or inert inside the body does not count as reachable. While the body
 * itself has the focus it keeps its tab stop (removing it would drop the focus to the page); it is re-checked on blur.
 */
function useReachableBody(enabled: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  const [reachable, setReachable] = useState(false);
  useEffect(() => {
    const body = ref.current;
    if (!enabled || body === null) return undefined;
    /** A control the keyboard can reach: in the tab order (any negative tabindex takes it out, R-K-4), not inside a
     * hidden or inert part of the body (the body's own inert, edit mode, is left to the browser) and rendered. */
    const reachableControl = (el: Element) => {
      if ((el as HTMLElement | SVGElement).tabIndex < 0) return false;
      const shut = el.closest("[hidden],[inert]");
      if (shut !== null && shut !== body && body.contains(shut)) return false;
      // jsdom has no checkVisibility: there, every control counts as rendered
      const { checkVisibility } = el as Partial<Pick<HTMLElement, "checkVisibility">>;
      return checkVisibility === undefined || checkVisibility.call(el);
    };
    const check = () => {
      const overflows = body.scrollHeight > body.clientHeight;
      const needed = overflows && ![...body.querySelectorAll(FOCUSABLE)].some(reachableControl);
      setReachable((was) => (was && !needed && document.activeElement === body ? true : needed));
    };
    let frame = 0;
    const soon = () => {
      if (frame === 0)
        frame = requestAnimationFrame(() => {
          frame = 0;
          check();
        });
    };
    const sizes = new ResizeObserver(check);
    const watchChildren = () => {
      sizes.disconnect();
      sizes.observe(body);
      for (const child of body.children) sizes.observe(child);
    };
    const changes = new MutationObserver((records) => {
      if (records.some((record) => record.type === "childList" && record.target === body)) watchChildren();
      soon();
    });
    watchChildren();
    changes.observe(body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: [
        "href",
        "disabled",
        "tabindex",
        "contenteditable",
        "controls",
        "type",
        "hidden",
        "inert",
      ],
    });
    body.addEventListener("focusout", soon);
    check();
    return () => {
      cancelAnimationFrame(frame);
      sizes.disconnect();
      changes.disconnect();
      body.removeEventListener("focusout", soon);
    };
  }, [enabled]);
  return { ref, reachable: enabled && reachable };
}

/**
 * A flat translucent card. As a `section` it is a landmark: it is named by `aria-label` or, failing that, by its
 * header title. With `scrollBody`, a body that scrolls with nothing focusable in it becomes a tab stop (wi-k), named
 * after the title plus "content"; it is a `group` inside a card that is already a named landmark (no second region of
 * the same name) and a `region` otherwise.
 */
export function Card({
  as: Tag = "section",
  header,
  scrollBody = false,
  children,
  className,
  ...rest
}: CardProps) {
  // A `div` takes the same props as a `section`; the cast only quiets the element type of `ref`.
  const Component = Tag as "section";
  const titleId = useId();
  const bodyNameId = useId();
  const named =
    Tag === "section" &&
    rest["aria-label"] === undefined &&
    rest["aria-labelledby"] === undefined &&
    header !== undefined;
  const isRegion =
    Tag === "section" &&
    (header !== undefined || rest["aria-label"] !== undefined || rest["aria-labelledby"] !== undefined);
  const { ref: bodyRef, reachable } = useReachableBody(scrollBody);
  const bodyName =
    header === undefined
      ? { "aria-label": "Card content" }
      : { "aria-labelledby": `${titleId} ${bodyNameId}` };
  return (
    <Component
      {...rest}
      aria-labelledby={named ? titleId : rest["aria-labelledby"]}
      className={className === undefined ? styles["card"] : `${styles["card"] ?? ""} ${className}`}
    >
      {header !== undefined && (
        <div className={styles["header"]}>
          <h2 id={titleId} className={styles["title"]}>
            {header.title}
          </h2>
          {header.meta !== undefined && <span className={styles["meta"]}>{header.meta}</span>}
        </div>
      )}
      {/* a scrolling body's name is the title plus this word, so it does not repeat the card's own name (hidden: never
          shown or read on its own) */}
      {reachable && header !== undefined && (
        <span id={bodyNameId} hidden>
          content
        </span>
      )}
      {scrollBody ? (
        <div
          ref={bodyRef}
          className={styles["body"]}
          data-card-body
          {...(reachable ? { tabIndex: 0, role: isRegion ? "group" : "region", ...bodyName } : {})}
        >
          {children}
        </div>
      ) : (
        children
      )}
    </Component>
  );
}
