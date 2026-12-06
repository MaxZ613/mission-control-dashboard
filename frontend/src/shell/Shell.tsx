import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import {
  AGENTS_LAYOUT_ID,
  ConfirmDialog,
  layoutActionsFor,
  selectActiveLayout,
  selectDirty,
  useEditStore,
  useLayoutsSync,
  useLayoutStore,
} from "@/layout";
import { useAlertToasts } from "@/alerts/useAlertToasts";
import { useDeskOpenRequests } from "@/alerts/desk";
import { DeskReplyCard } from "@/alerts/DeskReplyCard";
import { usePresenceAlerts } from "@/security/usePresenceAlerts";
import { AgentsPage } from "@/agents/AgentsPage";
import { Button } from "@/ui";
import { useAgentsView, type AgentsMode } from "./agentsView";
import { BackendBanner } from "./BackendBanner";
import { Dashboard } from "./Dashboard";
import { OpenSettingsContext, type SettingsTab } from "./settingsLink";
import { SettingsView } from "./SettingsView";
import styles from "./shell.module.css";
import { Sidebar, type View } from "./Sidebar";
import { usePrivacyKey } from "./usePrivacyKey";

/** The Settings view, on the tab a deep link named (else the remembered one). */
const settingsView = (tab: SettingsTab | undefined): View =>
  tab === undefined ? { kind: "settings" } : { kind: "settings", tab };

/** The app (inside the `WindowFrame`): sidebar, the backend banner, and a layout's dashboard, the settings view or (B6a)
 * the Agents page. HC-app: the Agents page and the Agents grid layout switch both ways, the sidebar entry opens the one
 * chosen last, and a reload on the Agents page comes back to it (`agentsView.ts`). */
export function Shell() {
  const layouts = useLayoutStore((s) => s.layouts);
  const layout = useLayoutStore(selectActiveLayout);
  const setActive = useLayoutStore((s) => s.setActive);
  const actions = layoutActionsFor(useQueryClient());
  const [view, setViewState] = useState<View>(() =>
    useAgentsView.getState().onPage ? { kind: "agents" } : { kind: "layout" },
  );
  const setView = (next: View) => {
    setViewState(next);
    useAgentsView.getState().setOnPage(next.kind === "agents");
  };
  const setAgentsMode = useAgentsView((s) => s.setMode);
  const hasGrid = layouts.some((entry) => entry.id === AGENTS_LAYOUT_ID);
  const ready = useLayoutsSync();
  // A layout the sidebar chose while the open one has unsaved edits: waits for the answer to "Discard changes?". HC-app:
  // `mode`, the Agents view a page/grid switch chose, is remembered only once the switch really happens. (s4-ui: `tab`,
  // the Settings tab a deep link asked for.)
  const [switchTo, setSwitchTo] = useState<{ to: string; mode?: AgentsMode; tab?: SettingsTab } | null>(null);
  // HC-app: after a page/grid switch the button pressed is gone; the focus goes to its counterpart in the new view
  const focusSwitch = useRef(false);
  useEffect(() => {
    if (!focusSwitch.current) return;
    const target = document.querySelector<HTMLElement>("[data-agents-switch]");
    if (target === null) return; // not rendered yet (the layouts still loading): the next render tries again
    focusSwitch.current = false;
    target.focus();
  });
  const SETTINGS = "#settings";
  const AGENTS = "#agents";
  const switched = (mode: AgentsMode | undefined) => {
    if (mode === undefined) return;
    setAgentsMode(mode);
    focusSwitch.current = true;
  };
  /** A view that is not a layout (Settings, the Agents page): unsaved edits of the open layout ask first. */
  const leaveFor = (target: typeof SETTINGS | typeof AGENTS, mode?: AgentsMode, tab?: SettingsTab) => {
    const edit = useEditStore.getState();
    if (edit.saving) return;
    if (edit.editing && selectDirty(edit))
      setSwitchTo({ to: target, ...(mode && { mode }), ...(tab && { tab }) });
    else {
      if (edit.editing) edit.end();
      setView(target === SETTINGS ? settingsView(tab) : { kind: "agents" });
      switched(mode);
    }
  };
  /** s4-ui: "Settings → Launch & approvals" lines elsewhere open that tab. */
  const openSettings = (tab: SettingsTab) => {
    leaveFor(SETTINGS, undefined, tab);
  };
  const go = (id: string) => {
    // Saved on the backend (the active layout survives a restart); until the backend's layouts have loaded it is only local.
    if (!actions.activate(id).ok) setActive(id);
    setView({ kind: "layout" });
  };
  const choose = (id: string, mode?: AgentsMode) => {
    const edit = useEditStore.getState();
    if (edit.saving) return; // Done is in flight: nothing to switch to until it has settled
    if (edit.editing && id !== layout.id) {
      if (selectDirty(edit)) {
        setSwitchTo({ to: id, ...(mode && { mode }) });
        return;
      }
      edit.end();
    }
    go(id);
    switched(mode);
  };
  /** The sidebar's Agents entry: the page, or the grid layout when that was the last choice (and the preset exists). */
  const openAgents = () => {
    if (useAgentsView.getState().mode === "grid" && hasGrid) choose(AGENTS_LAYOUT_ID);
    else leaveFor(AGENTS);
  };
  usePrivacyKey();
  usePresenceAlerts(); // B1: Hello key alerts as toasts
  // A4: agent alerts as OS toasts; a click opens the Agents page (B6a: the page itself, whatever the remembered choice:
  // the page always shows the clicked runs, a customised grid might not)
  useAlertToasts({
    agentsVisible: view.kind === "agents" || (view.kind === "layout" && layout.id === AGENTS_LAYOUT_ID),
    openAgents: () => {
      leaveFor(AGENTS);
    },
    openSettings, // b9b F1: a Hello key toast opens Settings → Launch & approvals
  });
  useDeskOpenRequests(() => {
    leaveFor(AGENTS); // 5.2 CM: the desk's "open" selects a run on the Agents page (a dirty layout edit still asks first)
  });
  return (
    <div className={styles["shell"]}>
      <Sidebar
        layouts={layouts}
        activeLayoutId={layout.id}
        view={view}
        onSelectLayout={choose}
        onSelectSettings={() => {
          leaveFor(SETTINGS);
        }}
        onSelectAgents={openAgents}
      />
      <main className={styles["main"]}>
        <BackendBanner />
        <div className={styles["page"]}>
          {view.kind === "settings" ? (
            <SettingsView tab={view.tab} />
          ) : view.kind === "agents" ? (
            <OpenSettingsContext value={openSettings}>
              <AgentsPage
                onOpenGrid={
                  hasGrid
                    ? () => {
                        choose(AGENTS_LAYOUT_ID, "grid");
                      }
                    : undefined
                }
              />
            </OpenSettingsContext>
          ) : ready ? (
            <Dashboard
              layout={layout}
              extra={
                layout.id === AGENTS_LAYOUT_ID ? (
                  <Button
                    data-agents-switch=""
                    onClick={() => {
                      leaveFor(AGENTS, "page");
                    }}
                  >
                    Agents page
                  </Button>
                ) : undefined
              }
            />
          ) : (
            <div role="status" aria-busy="true" aria-label="Loading layouts" />
          )}
        </div>
      </main>
      <DeskReplyCard />
      {switchTo !== null && (
        <ConfirmDialog
          title={`Discard changes to ${layout.name}?`}
          text="You haven't pressed Done, so the changes to this layout would be lost."
          confirmLabel="Discard"
          cancelLabel="Keep editing"
          onConfirm={() => {
            const { to: id, mode, tab } = switchTo;
            setSwitchTo(null);
            useEditStore.getState().end();
            if (id === SETTINGS) setView(settingsView(tab));
            else if (id === AGENTS) setView({ kind: "agents" });
            else go(id);
            switched(mode);
          }}
          onCancel={() => {
            setSwitchTo(null);
          }}
        />
      )}
    </div>
  );
}
