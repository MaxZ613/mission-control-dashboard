import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import {
  useEffect,
  useRef,
  useState,
  type DragEvent,
  type KeyboardEvent,
  type ReactElement,
  type ReactNode,
} from "react";
import {
  AGENTS_LAYOUT_ID,
  isEdited,
  newPresetCards,
  selectDirty,
  useEditStore,
  usePresetVersions,
  userLayouts,
  type Layout,
} from "@/layout";
import { IconButton, NavItem, Tooltip } from "@/ui";
import { AgentsIcon, ChartIcon, FocusIcon, GridIcon, LayoutIcon } from "../icons";
import { ManageIcon, MoreIcon, PlusIcon } from "./icons";
import styles from "./layouts.module.css";
import type { LayoutsUi, Scope } from "./useLayoutsUi";

const LAYOUT_ICONS: Record<string, () => ReactElement> = {
  overview: GridIcon,
  focus: FocusIcon,
  markets: ChartIcon,
  agents: AgentsIcon,
};

export function layoutIcon(id: string): ReactElement {
  const Icon = LAYOUT_ICONS[id] ?? LayoutIcon;
  return <Icon />;
}

interface RowProps {
  layout: Layout;
  ui: LayoutsUi;
  scope: Scope;
  active: boolean;
  /** Icons only: no ⋯ menu, no inline rename, no dragging (the manage dialog has them). */
  collapsed: boolean;
  /** Position among your layouts (-1 for a preset) and how many there are. */
  position: number;
  count: number;
  /** The layout whose button takes focus if this one is deleted. */
  neighbour: string | null;
  onPick: (id: string) => void;
  dragging: string | null;
  onDragging: (id: string | null) => void;
  onDropOn: (id: string) => void;
  /** Shown under the row (the manager's "the default has changed" line). */
  after: ((layout: Layout) => ReactNode) | undefined;
}

function LayoutRow({
  layout,
  ui,
  scope,
  active,
  collapsed,
  position,
  count,
  neighbour,
  onPick,
  dragging,
  onDragging,
  onDropOn,
  after,
}: RowProps) {
  const mine = layout.builtin === undefined;
  const edited = isEdited(layout);
  // SS: the sidebar's dot means unsaved edits (the edit draft differs from what editing began with), for any layout; the
  // manager's dot keeps meaning "edited from the default" (a preset whose saved copy differs from the built-in)
  const unsaved = useEditStore((s) => s.layoutId === layout.id && selectDirty(s));
  const dotted = scope === "nav" ? unsaved : edited;
  const note = scope === "nav" ? "Unsaved changes" : "Edited from the default";
  const known = usePresetVersions((s) => s.known[layout.id]);
  const newCards = newPresetCards(layout, known).length;
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(layout.name);
  const [problem, setProblem] = useState<string | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const skipBlur = useRef(false);
  const renameAsked = useRef(false);
  const wasRenaming = useRef(false);
  const noteId = `layout-edited-${scope}-${layout.id}`;

  // Back from renaming: keyboard focus returns to the row's button.
  useEffect(() => {
    if (wasRenaming.current && !renaming) button.current?.focus({ preventScroll: true });
    wasRenaming.current = renaming;
  }, [renaming]);

  const cancel = (): void => {
    skipBlur.current = true;
    setRenaming(false);
    setProblem(null);
  };
  const commit = (): void => {
    const name = draft.trim();
    if (name === layout.name) {
      cancel();
      return;
    }
    const result = ui.actions.rename(layout.id, name);
    if (result.ok) {
      skipBlur.current = true;
      setRenaming(false);
    } else setProblem(result.error);
  };
  const onKey = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      cancel();
    }
  };

  if (renaming)
    return (
      <div className={styles["row"]} data-layout-id={layout.id}>
        <form
          className={styles["renameForm"]}
          onSubmit={(event) => {
            event.preventDefault();
            commit();
          }}
        >
          <input
            data-rename
            className={styles["renameInput"]}
            aria-label={`Name of ${layout.name}`}
            aria-invalid={problem !== null}
            aria-describedby={problem === null ? undefined : `${noteId}-error`}
            // eslint-disable-next-line jsx-a11y/no-autofocus
            autoFocus
            value={draft}
            onFocus={(event) => {
              event.currentTarget.select();
            }}
            onChange={(event) => {
              setDraft(event.target.value);
              setProblem(null);
            }}
            onKeyDown={onKey}
            onBlur={() => {
              if (skipBlur.current) {
                skipBlur.current = false;
                return;
              }
              // Leaving the field saves a valid new name and drops anything else.
              if (draft.trim() !== layout.name && ui.actions.rename(layout.id, draft.trim()).ok) {
                setRenaming(false);
                return;
              }
              setRenaming(false);
              setProblem(null);
            }}
          />
          {problem !== null && (
            <p id={`${noteId}-error`} role="alert" className={styles["inlineError"]}>
              {problem}
            </p>
          )}
        </form>
      </div>
    );

  const label = (
    <NavItem
      ref={button}
      data-layout-focus={layout.id}
      active={active}
      aria-describedby={dotted ? noteId : undefined}
      onClick={() => {
        onPick(layout.id);
      }}
    >
      {layoutIcon(layout.id)}
      <span className={styles["rowLabel"]}>{layout.name}</span>
      {dotted && (
        <span
          className={styles["dot"]}
          aria-hidden="true"
          {...(scope === "nav" ? { "data-unsaved": "" } : { "data-edited": "" })}
        />
      )}
    </NavItem>
  );
  const entry = collapsed ? (
    <Tooltip content={dotted ? `${layout.name} (${note.toLowerCase()})` : layout.name}>{label}</Tooltip>
  ) : (
    label
  );

  const dragProps =
    mine && !collapsed
      ? {
          draggable: true,
          onDragStart: (event: DragEvent) => {
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", layout.id);
            onDragging(layout.id);
          },
          onDragEnd: () => {
            onDragging(null);
          },
        }
      : {};
  const dropProps =
    mine && !collapsed && dragging !== null
      ? {
          onDragOver: (event: DragEvent) => {
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
          },
          onDrop: (event: DragEvent) => {
            event.preventDefault();
            onDropOn(layout.id);
          },
        }
      : {};

  return (
    <>
      <div
        className={styles["row"]}
        data-layout-id={layout.id}
        data-dragging={dragging === layout.id ? "true" : undefined}
        data-drop={dragging !== null && dragging !== layout.id && mine ? "true" : undefined}
        {...dragProps}
        {...dropProps}
      >
        {entry}
        {dotted && (
          <span id={noteId} className={styles["srOnly"]}>
            {note}
          </span>
        )}
        {!collapsed && (
          <DropdownMenu.Root modal={false}>
            <DropdownMenu.Trigger asChild>
              <IconButton
                aria-label={`Options for ${layout.name}`}
                className={styles["more"] ?? ""}
                disabled={!ui.canManage}
              >
                <MoreIcon />
              </IconButton>
            </DropdownMenu.Trigger>
            <DropdownMenu.Portal>
              <DropdownMenu.Content
                className={styles["menu"]}
                align="end"
                sideOffset={6}
                onCloseAutoFocus={(event) => {
                  // Renaming focuses its own field; a delete focuses the next row.
                  if (renameAsked.current || ui.focusPending()) event.preventDefault();
                  renameAsked.current = false;
                }}
              >
                {mine && (
                  <DropdownMenu.Item
                    className={styles["menuItem"]}
                    onSelect={() => {
                      setDraft(layout.name);
                      setProblem(null);
                      renameAsked.current = true;
                      setRenaming(true);
                    }}
                  >
                    Rename
                  </DropdownMenu.Item>
                )}
                <DropdownMenu.Item
                  className={styles["menuItem"]}
                  onSelect={() => {
                    ui.duplicate(layout.id);
                  }}
                >
                  Duplicate
                </DropdownMenu.Item>
                {!mine && edited && (
                  <DropdownMenu.Item
                    className={styles["menuItem"]}
                    onSelect={() => {
                      ui.actions.reset(layout.id);
                    }}
                  >
                    Reset to default
                  </DropdownMenu.Item>
                )}
                {scope === "nav" && newCards > 0 && (
                  // SS (review finding 4): the full-width sidebar has no Manage layouts button, so a preset whose
                  // default gained cards opens the manager from here, where the offer is explained and can be turned
                  // down (Keep as is)
                  <DropdownMenu.Item
                    className={styles["menuItem"]}
                    onSelect={() => {
                      ui.openManage();
                    }}
                  >
                    Manage layouts…
                  </DropdownMenu.Item>
                )}
                {mine && (
                  <>
                    <DropdownMenu.Item
                      className={styles["menuItem"]}
                      disabled={position <= 0}
                      onSelect={() => {
                        ui.actions.move(layout.id, -1);
                      }}
                    >
                      Move up
                    </DropdownMenu.Item>
                    <DropdownMenu.Item
                      className={styles["menuItem"]}
                      disabled={position >= count - 1}
                      onSelect={() => {
                        ui.actions.move(layout.id, 1);
                      }}
                    >
                      Move down
                    </DropdownMenu.Item>
                    <DropdownMenu.Separator className={styles["menuSep"]} />
                    <DropdownMenu.Item
                      className={`${styles["menuItem"] ?? ""} ${styles["danger"] ?? ""}`}
                      onSelect={() => {
                        ui.remove(layout, scope, neighbour);
                      }}
                    >
                      Delete
                    </DropdownMenu.Item>
                  </>
                )}
              </DropdownMenu.Content>
            </DropdownMenu.Portal>
          </DropdownMenu.Root>
        )}
      </div>
      {after?.(layout)}
    </>
  );
}

export interface LayoutListProps {
  ui: LayoutsUi;
  layouts: readonly Layout[];
  activeLayoutId: string;
  /** Whether the dashboard (not Settings) is showing, so the active row is marked. */
  showActive: boolean;
  scope: Scope;
  collapsed: boolean;
  onPick: (id: string) => void;
  /** Shown under each row (the manager's "the default has changed" line). */
  rowExtra?: (layout: Layout) => ReactNode;
}

/** The presets ("Layouts"), then "Your layouts", then "+ New layout". Used by the sidebar and the manage dialog. */
export function LayoutList({
  ui,
  layouts,
  activeLayoutId,
  showActive,
  scope,
  collapsed,
  onPick,
  rowExtra,
}: LayoutListProps) {
  // In the sidebar the Agents preset is its own entry (with the attention badge), so it is not listed twice.
  const presets = layouts.filter(
    (layout) => layout.builtin !== undefined && !(scope === "nav" && layout.id === AGENTS_LAYOUT_ID),
  );
  const mine = userLayouts(layouts);
  const root = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState<string | null>(null);

  // After a delete or an Undo: focus the row that took its place (or the New button), once the list has updated.
  const { takeFocus, focusTick } = ui;
  useEffect(() => {
    const target = takeFocus(scope);
    if (target === null) return;
    const found =
      target.id === null
        ? null
        : root.current?.querySelector<HTMLElement>(`[data-layout-focus="${target.id}"]`);
    (found ?? root.current?.querySelector<HTMLElement>("[data-layouts-anchor]"))?.focus();
  }, [takeFocus, focusTick, scope, layouts]);

  const dropOn = (targetId: string): void => {
    const from = dragging;
    setDragging(null);
    if (from === null || from === targetId) return;
    const ids = mine.map((layout) => layout.id);
    const at = ids.indexOf(targetId);
    const rest = ids.filter((id) => id !== from);
    rest.splice(at, 0, from);
    ui.actions.reorder(rest);
  };

  const rows = (list: readonly Layout[], userRows: boolean) =>
    list.map((layout, index) => (
      <LayoutRow
        key={layout.id}
        layout={layout}
        ui={ui}
        scope={scope}
        active={showActive && layout.id === activeLayoutId}
        collapsed={collapsed}
        position={userRows ? index : -1}
        count={mine.length}
        neighbour={userRows ? (list[index + 1]?.id ?? list[index - 1]?.id ?? null) : null}
        onPick={onPick}
        dragging={dragging}
        onDragging={setDragging}
        onDropOn={dropOn}
        after={rowExtra}
      />
    ));

  return (
    <div ref={root} className={`${styles["list"] ?? ""} ${collapsed ? (styles["collapsed"] ?? "") : ""}`}>
      <p className={styles["group"]}>Layouts</p>
      {rows(presets, false)}
      <p className={styles["group"]} data-spaced>
        Your layouts
      </p>
      {rows(mine, true)}
      {collapsed ? (
        <>
          <Tooltip content="New layout">
            <IconButton
              aria-label="New layout"
              className={styles["newIcon"] ?? ""}
              data-layouts-anchor
              disabled={!ui.canManage}
              onClick={() => {
                ui.openNew();
              }}
            >
              <PlusIcon />
            </IconButton>
          </Tooltip>
          <Tooltip content="Manage layouts">
            <IconButton
              aria-label="Manage layouts"
              className={styles["newIcon"] ?? ""}
              disabled={!ui.canManage}
              onClick={() => {
                ui.openManage();
              }}
            >
              <ManageIcon />
            </IconButton>
          </Tooltip>
        </>
      ) : (
        <NavItem
          data-layouts-anchor
          disabled={!ui.canManage}
          title={
            ui.editing
              ? "Finish editing to change layouts"
              : ui.loaded
                ? undefined
                : "Layouts can be changed once the backend answers"
          }
          onClick={() => {
            ui.openNew();
          }}
        >
          <PlusIcon />
          <span className={styles["rowLabel"]}>New layout</span>
        </NavItem>
      )}
    </div>
  );
}
