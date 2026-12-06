import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentProps,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import ReactGridLayout, { useContainerWidth } from "react-grid-layout";
import { useSettings } from "@/settings";
import { useMediaQuery } from "@/shell/useMediaQuery";
import { breakpoints, densityValues, gridRowHeight } from "@/theme/tokens";
import { DRAG_HANDLE_CLASS, EditChromeContext, type EditChrome } from "./edit/chrome";
import { movedText, titleOf, widgetMin, type Direction } from "./edit/moves";
import { useEditStore } from "./edit/store";
import { stackedPlacement, stackForNarrow, type ColumnMode } from "./geometry";
import styles from "./LayoutGrid.module.css";
import { COLUMNS, type LayoutItem } from "./schema";

/** The window's column mode (plan D5): the layout's own 12 columns above 1100 px, 2 columns above 720, 1 at 720 and below (stage 1's CSS convention: `max-width`). */
export function useColumnMode(): ColumnMode {
  const wide = useMediaQuery(`(min-width: ${String(breakpoints.narrow + 1)}px)`);
  const medium = useMediaQuery(`(min-width: ${String(breakpoints.phone + 1)}px)`);
  return wide ? COLUMNS : medium ? 2 : 1;
}

/** What jsdom (and a hidden, zero-width container) measures: enough for the cards to lay out and be found by role. */
const FALLBACK_WIDTH = 1200;

/** How long a card the picker just added wears its highlight ring. */
export const FRESH_MS = 1500;

/** The arrow keys a picked-up card answers to. */
const ARROWS: Record<string, Direction> = {
  ArrowLeft: "left",
  ArrowRight: "right",
  ArrowUp: "up",
  ArrowDown: "down",
};

interface Cells {
  i: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

/**
 * `react-grid-layout` keeps a dragged or resized card's pixel position in a ref and only redraws when its layout changes,
 * which happens when the card crosses into a new cell: so the held card stood still, then jumped a column (measured: 95 px
 * steps while the pointer moved 5 px a frame; user, 2026-11-15). This wrapper redraws the grid once per animation frame
 * while a drag or resize is under way. The children are passed through unchanged, so React reuses the widgets' elements
 * and only the cards' positions are recomputed.
 */
function LiveGridLayout(props: ComponentProps<typeof ReactGridLayout>) {
  const [, setFrame] = useState(0);
  const pending = useRef(0);
  const redraw = useCallback(() => {
    if (pending.current !== 0) return;
    pending.current = requestAnimationFrame(() => {
      pending.current = 0;
      setFrame((n) => n + 1);
    });
  }, []);
  useEffect(
    () => () => {
      cancelAnimationFrame(pending.current);
    },
    [],
  );
  const settle = useCallback(() => {
    // A redraw left over from the drag must not land after the library has reset its drag state.
    cancelAnimationFrame(pending.current);
    pending.current = 0;
  }, []);
  const { onDrag, onResize, onDragStop, onResizeStop } = props;
  return (
    <ReactGridLayout
      {...props}
      onDrag={(...args) => {
        onDrag?.(...args);
        redraw();
      }}
      onResize={(...args) => {
        onResize?.(...args);
        redraw();
      }}
      onDragStop={(...args) => {
        settle();
        onDragStop?.(...args);
      }}
      onResizeStop={(...args) => {
        settle();
        onResizeStop?.(...args);
      }}
    />
  );
}

/**
 * The grid (stage 2 plan §3, G1, G2): a `react-grid-layout` grid of `rowHeight` rows (80 px comfortable, 64 px compact),
 * with the density's gap between cards. From 1100 px wide the cards sit where the layout puts them; narrower, they stack
 * in reading order (`stackedPlacement`) with their heights kept. Content that does not fit its card scrolls inside the
 * card (the Panel's body), never the page sideways.
 *
 * While a layout is edited (`useEditStore`) the grid draws the draft: cards are dragged by their handle and resized from
 * the bottom-right corner (push down, then float up), or picked up with the keyboard; every step goes to the edit store.
 */
export function LayoutGrid({
  items,
  renderItem,
}: {
  items: readonly LayoutItem[];
  renderItem: (item: LayoutItem) => ReactNode;
}) {
  const density = useSettings((s) => s.density);
  const animate = useSettings((s) => s.animateNumbers);
  const mode = useColumnMode();
  const { width, containerRef, mounted } = useContainerWidth({ measureBeforeMount: true });
  const gap = Number.parseInt(densityValues[density].gap, 10);
  const rowHeight = gridRowHeight[density];

  const editing = useEditStore((s) => s.editing);
  const saving = useEditStore((s) => s.saving);
  const draft = useEditStore((s) => s.draft);
  const carryId = useEditStore((s) => s.carry?.id ?? null);
  const announcement = useEditStore((s) => s.announcement);
  const editable = editing && mode === COLUMNS && !saving;

  // Cards sit in the DOM in reading order, so the tab order and a screen reader follow what the eye reads. While editing
  // the order stays as it was when editing began (a card that moves must not move in the DOM: it would lose focus).
  const source = editing ? draft : items;
  const ordered = useMemo(() => (editing ? [...source] : stackForNarrow(source)), [editing, source]);
  const layout = useMemo(
    () =>
      mode === COLUMNS
        ? ordered.map((item) => {
            const min = widgetMin(item.widget);
            return { i: item.id, x: item.x, y: item.y, w: item.w, h: item.h, minW: min.w, minH: min.h };
          })
        : stackedPlacement(ordered, mode),
    [ordered, mode],
  );

  // No glide on the first paint: cards appear where they belong. Later changes (a resize, the density switch) glide.
  const [settled, setSettled] = useState(false);
  useEffect(() => {
    if (!mounted) return;
    const frame = requestAnimationFrame(() => {
      setSettled(true);
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [mounted]);

  // Entering edit mode puts focus on the first handle (the Edit button is gone), so Tab walks the cards.
  const wasEditing = useRef(false);
  useEffect(() => {
    if (editing && !wasEditing.current)
      containerRef.current
        ?.querySelector<HTMLElement>(`.${DRAG_HANDLE_CLASS}`)
        ?.focus({ preventScroll: true });
    wasEditing.current = editing;
  }, [editing, mounted, containerRef]);

  // A card the picker just added: scroll to it, ring it for 1.5 s (not with reduced motion: the CSS decides), and focus
  // its handle so the keyboard user can move it at once.
  const added = useEditStore((s) => s.added);
  const [fresh, setFresh] = useState<string | null>(null);
  const freshTimer = useRef<number | undefined>(undefined);
  const freshFrame = useRef(0);
  useEffect(
    () => () => {
      window.clearTimeout(freshTimer.current);
      cancelAnimationFrame(freshFrame.current);
    },
    [],
  );
  useEffect(() => {
    if (added === null) return;
    useEditStore.getState().clearAdded();
    // The grid draws a new card a render after the draft has it, so look every frame until it is there (give up after a second).
    let frames = 0;
    cancelAnimationFrame(freshFrame.current);
    const find = () => {
      const handle = containerRef.current?.querySelector<HTMLElement>(`[data-handle-for="${added.id}"]`);
      if (handle === null || handle === undefined) {
        frames += 1;
        if (frames < 60) freshFrame.current = requestAnimationFrame(find);
        else document.querySelector<HTMLElement>("[data-edit-undo]")?.focus({ preventScroll: true });
        return;
      }
      handle.focus({ preventScroll: true });
      (handle as Partial<HTMLElement>).scrollIntoView?.({ block: "nearest", behavior: "smooth" }); // jsdom has none
      setFresh(added.id);
      window.clearTimeout(freshTimer.current);
      freshTimer.current = window.setTimeout(() => {
        setFresh((now) => (now === added.id ? null : now));
      }, FRESH_MS);
    };
    find();
  }, [added, containerRef]);

  // After a removal focus goes to the next card's handle (or the previous one's, or Undo): never to the page.
  const focusAfter = useRef<{ id: string | null } | null>(null);
  useEffect(() => {
    const wanted = focusAfter.current;
    if (wanted === null) return;
    focusAfter.current = null;
    const target =
      wanted.id === null
        ? null
        : containerRef.current?.querySelector<HTMLElement>(`[data-handle-for="${wanted.id}"]`);
    (target ?? document.querySelector<HTMLElement>("[data-edit-undo]"))?.focus({ preventScroll: true });
  }, [draft, containerRef]);

  /** A mouse drop or resize: the grid's final cells become the draft (one history step), and the change is announced. */
  const commitFromGrid = (placed: readonly Cells[], id: string | undefined, kind: "moved" | "resized") => {
    const edit = useEditStore.getState();
    const byId = new Map(placed.map((p) => [p.i, p]));
    const before = edit.draft;
    const next = before.map((item) => {
      const p = byId.get(item.id);
      return p === undefined ? item : { ...item, x: p.x, y: p.y, w: p.w, h: p.h };
    });
    if (!edit.commit(next) || id === undefined) return;
    const moved = next.find((item) => item.id === id);
    if (moved !== undefined) edit.announce(movedText(titleOf(moved.widget), kind, before, next, id));
  };

  // The window got narrower (or a save began) while a card was picked up: it goes down where it is.
  useEffect(() => {
    if (!editable && useEditStore.getState().carry !== null) useEditStore.getState().drop();
  }, [editable]);

  /** A mouse drag or resize begins: a card picked up with the keyboard is put down first (the grid would otherwise keep a position the draft refuses). */
  const putDownCarry = () => {
    if (useEditStore.getState().carry !== null) useEditStore.getState().drop();
  };

  const removeItem = (id: string) => {
    const index = draft.findIndex((d) => d.id === id);
    focusAfter.current = { id: (draft[index + 1] ?? draft[index - 1])?.id ?? null };
    useEditStore.getState().remove(id);
  };

  const chromeFor = (item: LayoutItem): EditChrome => ({
    itemId: item.id,
    title: titleOf(item.widget),
    picked: carryId === item.id,
    onRemove: () => {
      if (editable) removeItem(item.id);
    },
    onHandleBlur: () => {
      // Leaving a picked-up card (Tab, a click elsewhere) puts it down where it is.
      if (useEditStore.getState().carry?.id === item.id) useEditStore.getState().drop();
    },
    onHandleKeyDown: (event: KeyboardEvent<HTMLButtonElement>) => {
      const edit = useEditStore.getState();
      if (!editable || edit.saving || event.ctrlKey || event.metaKey || event.altKey) return;
      const picked = edit.carry?.id === item.id;
      if (event.key === "Delete") {
        event.preventDefault();
        removeItem(item.id);
        return;
      }
      const confirmKey = event.key === "Enter" || event.key === " ";
      if (!picked) {
        if (confirmKey) {
          event.preventDefault();
          edit.pickUp(item.id);
        }
        return;
      }
      const direction = ARROWS[event.key];
      if (confirmKey) {
        event.preventDefault();
        edit.drop();
      } else if (event.key === "Escape") {
        event.preventDefault();
        edit.cancelCarry();
      } else if (direction !== undefined) {
        event.preventDefault();
        edit.carryStep(direction, event.shiftKey);
      }
    },
  });

  return (
    <div
      ref={containerRef}
      className={styles["grid"]}
      data-mode={mode}
      data-settled={settled}
      data-animate={animate}
      data-editing={editable}
    >
      {mounted && (
        <LiveGridLayout
          width={width > 0 ? width : FALLBACK_WIDTH}
          layout={layout}
          gridConfig={{
            cols: mode,
            rowHeight,
            margin: [gap, gap],
            containerPadding: [0, 0],
            maxRows: Infinity,
          }}
          dragConfig={{ enabled: editable, handle: `.${DRAG_HANDLE_CLASS}` }}
          resizeConfig={{ enabled: editable, handles: ["se"] }}
          onDragStart={putDownCarry}
          onResizeStart={putDownCarry}
          onDragStop={(placed, _old, item) => {
            commitFromGrid(placed, item?.i, "moved");
          }}
          onResizeStop={(placed, _old, item) => {
            commitFromGrid(placed, item?.i, "resized");
          }}
        >
          {ordered.map((item) => (
            <div
              key={item.id}
              className={styles["cell"]}
              data-widget={item.widget}
              data-fresh={fresh === item.id ? "true" : undefined}
            >
              <EditChromeContext value={editing ? chromeFor(item) : null}>
                {renderItem(item)}
              </EditChromeContext>
            </div>
          ))}
        </LiveGridLayout>
      )}
      <VisuallyHidden>
        <div role="status" aria-live="polite" aria-atomic="true" aria-label="Layout editing">
          <span key={announcement.n}>{announcement.text}</span>
        </div>
      </VisuallyHidden>
    </div>
  );
}
