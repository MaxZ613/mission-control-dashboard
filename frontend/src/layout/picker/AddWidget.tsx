import * as Dialog from "@radix-ui/react-dialog";
import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { useId, useRef, useState, type KeyboardEvent } from "react";
import { Button } from "@/ui";
import { arrowChoice } from "@/ui/arrowSelect";
import { allWidgets } from "@/widgets/registry";
import {
  CATEGORY_NAMES,
  WIDGET_CATEGORIES,
  type WidgetCategory,
  type WidgetDefinition,
} from "@/widgets/types";
import { useEditStore } from "../edit/store";
import { MAX_ITEMS } from "../schema";
import { Footprint, toneOf, WidgetIcon } from "./icons";
import styles from "./picker.module.css";

/** The picker shows a search box only when there are more widgets than this. */
export const SEARCH_THRESHOLD = 8;

/** wi-j4: a picker tab: every widget, or one category. */
export type PickerTab = "all" | WidgetCategory;

/** The widgets a search leaves (every widget for an empty search): the query is part of the title or the description. */
export function matchWidgets(
  widgets: readonly WidgetDefinition[],
  query: string,
): readonly WidgetDefinition[] {
  const needle = query.trim().toLowerCase();
  if (needle === "") return widgets;
  return widgets.filter(
    (w) => w.title.toLowerCase().includes(needle) || (w.description ?? "").toLowerCase().includes(needle),
  );
}

/** wi-j4: the tabs to show and how many widgets each holds: All first, then each category that has a widget, in order. */
export function pickerTabs(
  widgets: readonly WidgetDefinition[],
): { tab: PickerTab; name: string; count: number }[] {
  const categories = WIDGET_CATEGORIES.map((category) => ({
    tab: category,
    name: CATEGORY_NAMES[category],
    count: widgets.filter((w) => w.category === category).length,
  })).filter((entry) => entry.count > 0);
  return [{ tab: "all", name: "All", count: widgets.length }, ...categories];
}

const ignoredOnTabs = new Set(["ArrowUp", "ArrowDown"]); // a horizontal tablist: Up and Down do nothing (APG)

/**
 * The Add widget button and its dialog (stage 2 §3.2, G3). Every registered widget is a card: title, description, a
 * static preview (an icon and the footprint of its default size; never live data, which would leak at higher privacy
 * levels) and "On this layout" when one is already there. Up and Down (and Home and End) move between the cards, Enter
 * adds, Escape closes. The widget is added once the dialog has closed, so the announcement is heard and focus can go
 * to the new card (the grid takes it from there).
 *
 * wi-j4: tabs above the list (the WAI-ARIA tabs pattern, horizontal, as SettingsView: one tab stop, Left, Right, Home
 * and End move and choose). All comes first and is the flat list of before; then one tab per category that has a
 * widget. The tab resets to All on every open. A non-empty search looks through every widget: the All tab is shown
 * chosen while it lasts, and clearing it goes back to the tab that was chosen. Focus on open goes where it did before
 * the tabs: the search box when there is one, else the first card.
 */
export function AddWidget({
  disabled,
  widgets,
}: {
  disabled: boolean;
  /** The list to show (tests pass their own); the registry's widgets by default. */
  widgets?: readonly WidgetDefinition[];
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const [tab, setTab] = useState<PickerTab>("all");
  const [announcement, setAnnouncement] = useState("");
  const chosen = useRef<WidgetDefinition | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const base = useId();
  const draft = useEditStore((s) => s.draft);
  const all = widgets ?? allWidgets();
  const tabs = pickerTabs(all);
  const remembered = tabs.find((t) => t.tab === tab);
  if (remembered === undefined) setTab("all"); // (adjust state while rendering) the chosen tab has lost its widgets
  const searching = query.trim() !== "";
  // while a search runs it covers every widget, so All is the chosen tab
  const selected: PickerTab = searching || remembered === undefined ? "all" : tab;
  // what a screen reader hears (a polite live region): the search hint while it shows, or why the search went away
  const returnTo = searching && tab !== "all" ? remembered?.name : undefined;
  const hint =
    returnTo === undefined
      ? undefined
      : `Searching every widget. Clear the search to go back to ${returnTo}.`;
  const spoken = hint ?? announcement;
  const inTab = selected === "all" ? all : all.filter((w) => w.category === selected);
  const shown = matchWidgets(inTab, query);
  const searchable = all.length > SEARCH_THRESHOLD;
  const full = draft.length >= MAX_ITEMS;
  const current = Math.min(active, Math.max(shown.length - 1, 0));
  const tabId = (t: PickerTab) => `${base}-tab-${t}`;
  const panelId = `${base}-panel`;

  const cards = (): HTMLButtonElement[] => [
    ...(list.current?.querySelectorAll<HTMLButtonElement>("button[data-card]") ?? []),
  ];
  const move = (to: number) => {
    const found = cards();
    const index = Math.max(0, Math.min(found.length - 1, to));
    setActive(index);
    found[index]?.focus();
  };

  /**
   * Choosing a category while searching ends the search (the search covers every widget, a category tab one group), by
   * click and by arrow key alike: the tabs select as focus moves (APG automatic activation), so a key and a click must
   * mean the same. The end is announced, so the typed text never goes silently.
   */
  const choose = (next: PickerTab, focus: boolean) => {
    setTab(next);
    setActive(0);
    if (next !== "all" && searching) {
      setQuery("");
      const name = tabs.find((t) => t.tab === next)?.name ?? "";
      setAnnouncement(`Search cleared. Showing ${name}.`);
    } else setAnnouncement("");
    if (focus) document.getElementById(tabId(next))?.focus();
  };

  const onListKey = (event: KeyboardEvent<HTMLUListElement>) => {
    const found = cards();
    const index = found.findIndex((b) => b === document.activeElement);
    if (index < 0) return;
    const target: Record<string, number> = {
      ArrowDown: index + 1,
      ArrowRight: index + 1,
      ArrowUp: index - 1,
      ArrowLeft: index - 1,
      Home: 0,
      End: found.length - 1,
    };
    const to = target[event.key];
    if (to === undefined) return;
    event.preventDefault();
    if (to < 0 && search.current !== null) {
      search.current.focus();
      return;
    }
    move(to);
  };

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          chosen.current = null;
          setQuery("");
          setActive(0);
          setTab("all");
          setAnnouncement("");
        }
      }}
    >
      <Dialog.Trigger asChild>
        <Button disabled={disabled}>Add widget</Button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content
          className={styles["dialog"]}
          onOpenAutoFocus={(event) => {
            // as before the tabs: the search box, else the first card (Radix would pick the first tab, now first in order)
            const target = search.current ?? cards()[0];
            if (target === undefined) return;
            event.preventDefault();
            target.focus();
          }}
          onCloseAutoFocus={(event) => {
            const widget = chosen.current;
            chosen.current = null;
            if (widget === null) return; // closed without adding: focus goes back to the Add widget button
            const edit = useEditStore.getState();
            const placed = edit.add(widget.id, widget.defaultSize);
            if (placed === null) return; // nothing added: the dialog's own focus return (the Add widget button) applies
            event.preventDefault(); // the new card takes focus instead (the grid does it)
            edit.reveal(placed.id);
          }}
        >
          <Dialog.Title className={styles["title"]}>Add a widget</Dialog.Title>
          <Dialog.Description className={styles["lead"]}>
            {full
              ? `This layout holds the most cards it can (${String(MAX_ITEMS)}). Remove one to add another.`
              : "It goes in the first free spot at its default size. You can move and resize it after."}
          </Dialog.Description>
          {/* the tabs wrap onto a second line in a narrow dialog: nothing scrolls sideways */}
          <div role="tablist" aria-label="Widget categories" className={styles["tabs"]}>
            {tabs.map((entry, index) => (
              <button
                key={entry.tab}
                type="button"
                role="tab"
                id={tabId(entry.tab)}
                aria-selected={entry.tab === selected}
                aria-controls={panelId}
                tabIndex={entry.tab === selected ? 0 : -1}
                className={styles["tab"]}
                onClick={() => {
                  choose(entry.tab, false);
                }}
                onKeyDown={(event) => {
                  if (ignoredOnTabs.has(event.key)) return;
                  const next = arrowChoice(event, index, tabs);
                  if (next === undefined) return;
                  event.preventDefault();
                  choose(next.tab, true);
                }}
              >
                {/* the name is the visible text plus "widgets" for a screen reader ("Projects 5 widgets"), so the
                    visible label stays inside the accessible name (WCAG 2.5.3) */}
                <span>{entry.name}</span>{" "}
                <span className={`mono ${styles["count"] ?? ""}`}>{String(entry.count)}</span>
                <VisuallyHidden>{entry.count === 1 ? " widget" : " widgets"}</VisuallyHidden>
              </button>
            ))}
          </div>
          {searchable && (
            <input
              ref={search}
              type="search"
              className={styles["search"]}
              aria-label="Search widgets"
              placeholder="Search widgets"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
                setActive(0);
                setAnnouncement("");
              }}
              onKeyDown={(event) => {
                if (event.key === "ArrowDown") {
                  event.preventDefault();
                  move(0);
                }
              }}
            />
          )}
          {hint !== undefined && (
            // seen here, heard through the live region below (so it is not read twice)
            <p className={styles["hint"]} aria-hidden="true">
              {hint}
            </p>
          )}
          {/* always mounted, so a change is announced: typing from a category tab, or a tab choice ending the search */}
          <VisuallyHidden role="status">{spoken}</VisuallyHidden>
          <div
            role="tabpanel"
            id={panelId}
            aria-labelledby={tabId(selected)}
            className={styles["panel"]}
            // with no card to focus, the panel itself is the Tab stop (APG tabs; SettingsView's Sources panel does the same)
            tabIndex={shown.length === 0 ? 0 : undefined}
          >
            {shown.length === 0 ? (
              <p className={styles["empty"]} role="status">
                No widget matches “{query.trim()}”.
              </p>
            ) : (
              // The list only routes the arrow keys of the cards inside it (each card is a real button with a roving tabindex).
              // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions
              <ul ref={list} className={styles["list"]} aria-label="Widgets" onKeyDown={onListKey}>
                {shown.map((widget, index) => {
                  const count = draft.filter((item) => item.widget === widget.id).length;
                  return (
                    <li key={widget.id}>
                      <button
                        type="button"
                        data-card=""
                        data-widget={widget.id}
                        className={styles["card"]}
                        tabIndex={index === current ? 0 : -1}
                        aria-disabled={full ? true : undefined}
                        onFocus={() => {
                          setActive(index);
                        }}
                        onClick={() => {
                          if (full) return;
                          chosen.current = widget;
                          setOpen(false);
                        }}
                      >
                        <span
                          className={styles["preview"]}
                          style={{ color: toneOf(widget.id) }}
                          aria-hidden="true"
                        >
                          <WidgetIcon widget={widget.id} />
                          <Footprint w={widget.defaultSize.w} h={widget.defaultSize.h} />
                        </span>
                        <span className={styles["text"]}>
                          <span className={styles["name"]}>{widget.title}</span>
                          {widget.description !== undefined && (
                            <span className={styles["desc"]}>{widget.description}</span>
                          )}
                          <span className={styles["meta"]}>
                            <span>
                              {String(widget.defaultSize.w)}×{String(widget.defaultSize.h)} cells
                            </span>
                            {count > 0 && (
                              <span className={styles["here"]}>
                                On this layout{count > 1 ? ` · ${String(count)}` : ""}
                              </span>
                            )}
                          </span>
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
          <div className={styles["buttons"]}>
            <Dialog.Close asChild>
              <Button>Close</Button>
            </Dialog.Close>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
