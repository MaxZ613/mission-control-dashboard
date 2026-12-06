import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import type { ReactElement, ReactNode } from "react";
import { useAttentionSignals, type AttentionSignals } from "@/alerts/attentionSignals";
import { useWindowSignals } from "@/alerts/taskbar";
import { AGENTS_LAYOUT_ID, type Layout } from "@/layout";
import { Chip, IconButton, NavItem, Tooltip } from "@/ui";
import { AppMark } from "./AppMark";
import { AgentsIcon, MenuIcon, SettingsIcon } from "./icons";
import { LayoutNotices, ManageLayoutsDialog, NewLayoutDialog } from "./layouts/LayoutDialogs";
import { LayoutList, layoutIcon } from "./layouts/LayoutList";
import { useLayoutsUi, type LayoutsUi } from "./layouts/useLayoutsUi";
import type { SettingsTab } from "./settingsLink";
import styles from "./shell.module.css";
import { useMediaQuery } from "./useMediaQuery";

/** B6a: `agents` is the Agents page, a view of its own (not a layout). s4-ui: `settings` may name the tab to open. */
export type View = { kind: "layout" } | { kind: "settings"; tab?: SettingsTab } | { kind: "agents" };

export interface SidebarProps {
  layouts: readonly Layout[];
  activeLayoutId: string;
  view: View;
  onSelectLayout: (id: string) => void;
  onSelectSettings: () => void;
  /** B6a: the Agents entry opens the Agents page. */
  onSelectAgents: () => void;
}

/** The Agents entry is current on the Agents page and on the Agents grid preset (the page's "Grid layout"). */
const agentsActive = (view: View, activeLayoutId: string): boolean =>
  view.kind === "agents" || (view.kind === "layout" && activeLayoutId === AGENTS_LAYOUT_ID);

function Logo() {
  return (
    <div className={styles["brand"]}>
      <AppMark size={40} />
      <span className={styles["brand-name"]}>Mission control</span>
    </div>
  );
}

/** A nav entry; collapsed to its icon it gets a tooltip with its name (the name stays on the button for assistive tech). */
function Entry({
  collapsed,
  label,
  children,
}: {
  collapsed: boolean;
  label: string;
  children: ReactElement;
}) {
  return collapsed ? <Tooltip content={label}>{children}</Tooltip> : children;
}

type NavProps = SidebarProps & { ui: LayoutsUi; signals: AttentionSignals };

const attentionLabel = (count: number) => `${String(count)} ${count === 1 ? "needs" : "need"} attention`;

/**
 * What the Agents entry adds to "Agents" (SS): with something that needs you, the count ("3 need attention"); with nothing
 * that needs you but a finished turn, how many finished ("2 finished": B4, a finished turn is not in the count, so it gets
 * a dot, not a number); else nothing (null).
 */
function agentsNote({ needs, turn }: AttentionSignals): string | null {
  if (needs > 0) return attentionLabel(needs);
  if (turn > 0) return `${String(turn)} finished`;
  return null;
}

/** The sidebar's Agents entry: opens the Agents page (B6a); an amber chip counts what needs the user, and a lavender dot
 * says an agent has finished its turn when nothing needs the user (SS). */
function AgentsEntry({
  collapsed,
  active,
  onSelect,
  signals,
}: {
  collapsed: boolean;
  active: boolean;
  onSelect: () => void;
  signals: AttentionSignals;
}) {
  const note = agentsNote(signals);
  const name = note === null ? "Agents" : `Agents, ${note}`;
  return (
    <Entry collapsed={collapsed} label={name}>
      {/* The name comes from the content, not an aria-label (axe label-content-name-mismatch: an aria-label must start
          with the visible text, and "Agents" + "3" read as "Agents3"). With a count or the dot, the visible "Agents" and
          the chip or dot are hidden from assistive tech and one visually hidden text names it ("Agents, 3 need
          attention", "Agents, 2 finished"): it still starts with "Agents" (voice control), and the exact count is read
          once (the chip may say "99+"). */}
      <NavItem active={active} onClick={onSelect}>
        <AgentsIcon />
        {note === null ? (
          <span className={styles["nav-label"]}>Agents</span>
        ) : (
          <>
            <span className={styles["nav-label"]} aria-hidden="true">
              Agents
            </span>
            <VisuallyHidden>{name}</VisuallyHidden>
            {signals.needs > 0 ? (
              <Chip className={styles["nav-badge"] ?? ""} data-testid="agents-badge" aria-hidden="true">
                {signals.needs > 99 ? "99+" : String(signals.needs)}
              </Chip>
            ) : (
              <span className={styles["turn-dot"]} data-testid="agents-turn-dot" aria-hidden="true" />
            )}
          </>
        )}
      </NavItem>
    </Entry>
  );
}

function DesktopNav({
  layouts,
  activeLayoutId,
  view,
  onSelectLayout,
  onSelectSettings,
  onSelectAgents,
  ui,
  signals,
}: NavProps) {
  const collapsed = useMediaQuery("(max-width: 1100px)");
  return (
    <aside className={styles["sidebar"]}>
      <Logo />
      <nav aria-label="Main" className={styles["nav"]}>
        <LayoutList
          ui={ui}
          layouts={layouts}
          activeLayoutId={activeLayoutId}
          showActive={view.kind === "layout"}
          scope="nav"
          collapsed={collapsed}
          onPick={onSelectLayout}
        />
        <AgentsEntry
          collapsed={collapsed}
          active={agentsActive(view, activeLayoutId)}
          onSelect={onSelectAgents}
          signals={signals}
        />
      </nav>
      <div className={styles["bottom"]}>
        <Entry collapsed={collapsed} label="Settings">
          <NavItem active={view.kind === "settings"} onClick={onSelectSettings}>
            <SettingsIcon />
            <span className={styles["nav-label"]}>Settings</span>
          </NavItem>
        </Entry>
      </div>
    </aside>
  );
}

/** At 720 px and below the sidebar becomes a top bar; its entries sit in a Radix dropdown menu (arrow keys, Escape and focus return for free). */
function PhoneBar({
  layouts,
  activeLayoutId,
  view,
  onSelectLayout,
  onSelectSettings,
  onSelectAgents,
  ui,
  signals,
}: NavProps) {
  const note = agentsNote(signals);
  const item = (key: string, active: boolean, onSelect: () => void, icon: ReactNode, label: string) => (
    <DropdownMenu.Item
      key={key}
      className={styles["menu-item"]}
      data-active={active ? "true" : undefined}
      onSelect={onSelect}
    >
      {icon}
      {label}
    </DropdownMenu.Item>
  );
  return (
    <div className={styles["topbar"]}>
      <Logo />
      <DropdownMenu.Root modal={false}>
        <DropdownMenu.Trigger asChild>
          <IconButton aria-label="Menu" data-layouts-anchor>
            <MenuIcon />
          </IconButton>
        </DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Content className={styles["menu"]} align="end" sideOffset={8}>
            {layouts
              .filter((layout) => layout.id !== AGENTS_LAYOUT_ID)
              .map((layout) =>
                item(
                  layout.id,
                  view.kind === "layout" && layout.id === activeLayoutId,
                  () => {
                    onSelectLayout(layout.id);
                  },
                  layoutIcon(layout.id),
                  layout.name,
                ),
              )}
            <DropdownMenu.Separator className={styles["menu-sep"]} />
            <DropdownMenu.Item
              className={styles["menu-item"]}
              disabled={!ui.canManage}
              onSelect={() => {
                ui.openNew();
              }}
            >
              New layout…
            </DropdownMenu.Item>
            <DropdownMenu.Item
              className={styles["menu-item"]}
              disabled={!ui.canManage}
              onSelect={() => {
                ui.openManage();
              }}
            >
              Manage layouts…
            </DropdownMenu.Item>
            <DropdownMenu.Separator className={styles["menu-sep"]} />
            {item(
              AGENTS_LAYOUT_ID,
              agentsActive(view, activeLayoutId),
              onSelectAgents,
              <AgentsIcon />,
              note === null ? "Agents" : `Agents (${note})`,
            )}
            <DropdownMenu.Separator className={styles["menu-sep"]} />
            {item("settings", view.kind === "settings", onSelectSettings, <SettingsIcon />, "Settings")}
          </DropdownMenu.Content>
        </DropdownMenu.Portal>
      </DropdownMenu.Root>
    </div>
  );
}

/** The sidebar (248 px; icons only at 1100 px and below; a top bar with a menu at 720 px and below) and the layout dialogs and notices it owns. */
export function Sidebar(props: SidebarProps) {
  const phone = useMediaQuery("(max-width: 720px)");
  const ui = useLayoutsUi(props.onSelectLayout);
  const current = props.layouts.find((layout) => layout.id === props.activeLayoutId) ?? props.layouts[0];
  // SS: one answer for the Agents entry, the window title and the taskbar dot, so the three always agree
  const signals = useAttentionSignals();
  useWindowSignals(signals);
  return (
    <>
      {phone ? (
        <PhoneBar {...props} ui={ui} signals={signals} />
      ) : (
        <DesktopNav {...props} ui={ui} signals={signals} />
      )}
      {current !== undefined && <NewLayoutDialog ui={ui} layouts={props.layouts} current={current} />}
      <ManageLayoutsDialog
        ui={ui}
        layouts={props.layouts}
        activeLayoutId={props.activeLayoutId}
        showActive={props.view.kind === "layout"}
      />
      {!ui.manageOpen && <LayoutNotices ui={ui} />}
    </>
  );
}
