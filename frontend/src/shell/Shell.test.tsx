import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { PRESETS, useEditStore, useLayoutStore, type Layout } from "@/layout";
import { useSettings } from "@/settings";
import { getWidget } from "@/widgets/registry";
import { useAgentsView } from "./agentsView";
import { Shell } from "./Shell";
import { http } from "msw";
import {
  agentsHandlers,
  attentionBody,
  attentionItem,
  launchesBody,
  launchRequest,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { BASE, mockApi, renderApp, resetStores, stubMedia, unstubMedia } from "./test-utils";

beforeEach(() => {
  resetStores();
  mockApi();
});
afterEach(unstubMedia);

/** What a panel for `id` is called: the widget's title once W1-W4 land, else the placeholder's id. */
const panelName = (id: string) => getWidget(id)?.title ?? id;
const preset = (id: string): Layout => PRESETS.find((p) => p.id === id) ?? (PRESETS[0] as Layout);

function shownPanels(): string[] {
  return screen
    .getAllByRole("region")
    .map((region) => region.getAttribute("aria-labelledby"))
    .map((id) => (id === null ? "" : (document.getElementById(id)?.textContent ?? "")));
}

describe("the dashboard", () => {
  it("opens on Overview and shows one panel per item, in order (a placeholder for each widget not built yet)", async () => {
    renderApp(<Shell />);
    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(screen.getByText("Everything at a glance")).toBeInTheDocument();
    expect(shownPanels()).toEqual(preset("overview").items.map((item) => panelName(item.widget)));
    const missing = preset("overview").items.filter((item) => getWidget(item.widget) === undefined).length;
    expect(screen.queryAllByText("Widget not available")).toHaveLength(missing);
  });

  it("an id with no widget folder is a placeholder panel, never a crash", async () => {
    const broken: Layout = {
      id: "broken",
      name: "Broken",
      hint: "Has an unknown widget",
      version: 2,
      items: [{ id: "does-not-exist-1", widget: "does-not-exist", x: 0, y: 0, w: 12, h: 4 }],
    };
    useLayoutStore.setState({ layouts: [...useLayoutStore.getState().layouts, broken], activeId: "broken" });
    renderApp(<Shell />);
    const panel = await screen.findByRole("region", { name: "does-not-exist" });
    expect(within(panel).getByText("Widget not available")).toBeInTheDocument();
  });
});

describe("the sidebar", () => {
  it("lists the layouts with the active one marked, the Agents entry, and Settings at the bottom", () => {
    renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    for (const name of ["Overview", "Focus", "Markets"])
      expect(within(nav).getByRole("button", { name })).toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "Overview" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("button", { name: "Focus" })).not.toHaveAttribute("aria-current");
    expect(within(nav).getByRole("button", { name: "Agents" })).toBeEnabled();
    expect(within(nav).queryByText("Stage 3")).not.toBeInTheDocument();
    // the Agents preset is the Agents entry, not a second row under Layouts
    expect(within(nav).getAllByRole("button", { name: /^Agents/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Settings" })).toBeInTheDocument();
    expect(screen.getByText("Mission control")).toBeInTheDocument();
  });

  it("choosing a layout changes the heading, the hint and which panels show, and is remembered", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.click(screen.getByRole("button", { name: "Focus" }));
    expect(screen.getByRole("heading", { level: 1, name: "Focus" })).toBeInTheDocument();
    expect(screen.getByText("Deadlines and agents front and centre")).toBeInTheDocument();
    expect(shownPanels()).toEqual(preset("focus").items.map((item) => panelName(item.widget)));
    expect(screen.getByRole("button", { name: "Focus" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Overview" })).not.toHaveAttribute("aria-current");
    expect(useLayoutStore.getState().activeId).toBe("focus");
    expect(window.localStorage.getItem("mc.layout-active.v1")).toContain("focus");

    await user.click(screen.getByRole("button", { name: "Markets" }));
    expect(shownPanels()).toEqual(preset("markets").items.map((item) => panelName(item.widget)));
  });

  it("Agents opens the Agents page and is marked current; its badge counts what needs attention; Grid layout opens the preset", async () => {
    server.use(
      ...agentsHandlers({
        attention: attentionBody([attentionItem(), attentionItem({ run_id: "r-2", reason: "failed" })]),
      }),
    );
    const user = userEvent.setup();
    renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    const entry = await within(nav).findByRole("button", { name: "Agents, 2 need attention" });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent("2");
    await user.click(entry);
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(entry).toHaveAttribute("aria-current", "page");
    // B6a: the page, not a layout: its sections, and the active layout is unchanged
    // (s4-ui: Older starts folded: its card is there as a closed toggle; opened, it is the last)
    // (s5-c6: the Loops card sits before Older)
    await waitFor(() => {
      expect(shownPanels()).toEqual(["Needs you", "Running now", "Loops"]);
    });
    await user.click(screen.getByRole("button", { name: /^Older/, expanded: false }));
    await waitFor(() => {
      expect(shownPanels()).toEqual(["Needs you", "Running now", "Loops", "Older"]);
    });
    expect(useLayoutStore.getState().activeId).toBe("overview");
    expect(screen.queryByRole("button", { name: "Edit layout" })).not.toBeInTheDocument();
    // the Agents grid preset stays a layout, one click away; the entry stays current there
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    expect(useLayoutStore.getState().activeId).toBe("agents");
    expect(shownPanels()).toEqual(preset("agents").items.map((item) => panelName(item.widget)));
    expect(entry).toHaveAttribute("aria-current", "page");
  });

  it("HC-app: the grid's Agents page button goes back, and the Agents entry opens the one chosen last", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    const entry = within(nav).getByRole("button", { name: /^Agents/ });
    await user.click(entry);
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    expect(useLayoutStore.getState().activeId).toBe("agents");
    // the grid has the matching control in the same place; the page has no Agents page button of its own
    expect(screen.getByRole("button", { name: "Agents page" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Grid layout" })).not.toBeInTheDocument();
    // another layout and back: the grid, the last choice
    await user.click(within(nav).getByRole("button", { name: "Focus" }));
    expect(screen.queryByRole("button", { name: "Agents page" })).not.toBeInTheDocument();
    await user.click(entry);
    expect(useLayoutStore.getState().activeId).toBe("agents");
    expect(screen.getByRole("button", { name: "Agents page" })).toBeInTheDocument();
    expect(entry).toHaveAttribute("aria-current", "page");
    // back to the page, by keyboard (a plain button: Tab, Enter)
    const back = screen.getByRole("button", { name: "Agents page" });
    back.focus();
    expect(back).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Grid layout" })).toBeInTheDocument();
    await user.click(within(nav).getByRole("button", { name: "Focus" }));
    await user.click(entry);
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(window.localStorage.getItem("mc.agents-view.v1")).toContain('"mode":"page"');
  });

  it("HC-app: after a page/grid switch the focus is on the counterpart switch, not lost to the page", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.click(
      within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: /^Agents/ }),
    );
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Agents page" })).toHaveFocus();
    });
    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Grid layout" })).toHaveFocus();
    });
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
  });

  it("HC-app: a switch that did not happen (Done still saving) is not remembered", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.click(
      within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: /^Agents/ }),
    );
    act(() => {
      useEditStore.setState({ saving: true });
    });
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(useAgentsView.getState().mode).toBe("page");
    act(() => {
      useEditStore.setState({ saving: false });
    });
  });

  /** A reload: the in-memory store forgets (set to the opposite of what was saved), then reads only what was saved. */
  async function reload(forget: boolean) {
    const saved = window.localStorage.getItem("mc.agents-view.v1");
    useAgentsView.setState({ onPage: forget }); // (persist writes this too: the saved copy is put back)
    if (saved !== null) window.localStorage.setItem("mc.agents-view.v1", saved);
    await act(() => useAgentsView.persist.rehydrate());
  }

  it("HC-app: a reload on the Agents page comes back to it; anywhere else it does not", async () => {
    const user = userEvent.setup();
    const first = renderApp(<Shell />);
    await user.click(
      within(screen.getByRole("navigation", { name: "Main" })).getByRole("button", { name: /^Agents/ }),
    );
    expect(window.localStorage.getItem("mc.agents-view.v1")).toContain('"onPage":true');
    first.unmount();
    await reload(false);
    const second = renderApp(<Shell />);
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Grid layout" })).toBeInTheDocument();
    // Settings, then a reload: not the page
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(window.localStorage.getItem("mc.agents-view.v1")).toContain('"onPage":false');
    second.unmount();
    await reload(true);
    renderApp(<Shell />);
    expect(screen.queryByRole("heading", { level: 1, name: "Agents" })).not.toBeInTheDocument();
  });

  it("b9b F8: the badge and the page's Needs you count the open launch requests too (one count everywhere)", async () => {
    server.use(
      ...agentsHandlers({
        attention: attentionBody([attentionItem()]),
        launches: launchesBody({ requests: [launchRequest()] }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    const entry = await within(nav).findByRole("button", { name: "Agents, 2 need attention" });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent("2");
    await user.click(entry);
    expect(await screen.findByRole("button", { name: "Needs you 2" })).toBeInTheDocument();
  });

  it("the Agents badge is absent when nothing needs attention", async () => {
    let asked = 0;
    server.use(
      http.get(`${BASE}/api/agents/attention`, async ({ request }) => {
        asked += 1;
        return signedJson(request, attentionBody());
      }),
    );
    renderApp(<Shell />);
    await waitFor(() => {
      expect(asked).toBeGreaterThan(0);
    });
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("button", { name: "Agents" })).toBeInTheDocument();
    expect(within(nav).queryByTestId("agents-badge")).not.toBeInTheDocument();
  });

  it.each([
    [1, "Agents, 1 needs attention", "1"],
    [150, "Agents, 150 need attention", "99+"],
  ])("a count of %i is named '%s' and shows %s", async (count, name, shown) => {
    server.use(...agentsHandlers({ attention: attentionBody([attentionItem()], { count }) }));
    renderApp(<Shell />);
    const entry = await screen.findByRole("button", { name });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent(shown);
  });

  it("an unverified attention answer shows no badge (a squatter cannot fake a count)", async () => {
    server.use(...agentsHandlers({ attention: attentionBody([attentionItem()]), tamper: "wrong-proof" }));
    renderApp(<Shell />);
    await screen.findByRole("button", { name: "Agents" });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId("agents-badge")).not.toBeInTheDocument();
  });

  it("Settings opens the settings view, marks itself current, and a layout brings the dashboard back", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Settings" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Overview" })).not.toHaveAttribute("aria-current");
    expect(screen.queryByText("Everything at a glance")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Overview" }));
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
  });

  it("at 1100 px and below the entries are icons whose names show in tooltips", async () => {
    stubMedia(["(max-width: 1100px)"]);
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.tab();
    const focused = document.activeElement;
    expect(focused).toHaveAccessibleName("Overview");
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Overview");
  });

  it("at 720 px and below it is a top bar with a menu that holds the layouts and Settings", async () => {
    stubMedia(["(max-width: 720px)"]);
    const user = userEvent.setup();
    renderApp(<Shell />);
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    const items = screen.getAllByRole("menuitem").map((item) => item.textContent);
    expect(items).toEqual([
      "Overview",
      "Focus",
      "Markets",
      "New layout…",
      "Manage layouts…",
      "Agents",
      "Settings",
    ]);
    expect(screen.getByRole("menuitem", { name: "Agents" })).not.toHaveAttribute("aria-disabled");
    await user.click(screen.getByRole("menuitem", { name: "Markets" }));
    expect(screen.getByRole("heading", { level: 1, name: "Markets" })).toBeInTheDocument();
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
  });
});

describe("the P key", () => {
  const level = () => useSettings.getState().privacy;

  it("cycles privacy off → semi → full → off, upper or lower case", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    expect(level()).toBe("off");
    await user.keyboard("p");
    expect(level()).toBe("semi");
    expect(screen.getByRole("button", { name: "Privacy: semi" })).toHaveAttribute("aria-pressed", "true");
    await user.keyboard("P");
    expect(level()).toBe("full");
    expect(screen.getByRole("button", { name: "Privacy: full" })).toHaveAttribute("aria-pressed", "true");
    await user.keyboard("p");
    expect(level()).toBe("off");
    expect(screen.getByRole("button", { name: "Privacy: off" })).toHaveAttribute("aria-pressed", "false");
  });

  it("is ignored while typing in an input, a textarea, a select or an editable element", async () => {
    const user = userEvent.setup();
    renderApp(
      <>
        <Shell />
        <input aria-label="field" />
        <textarea aria-label="notes" />
        <select aria-label="pick">
          <option>a</option>
        </select>
        <div
          contentEditable
          suppressContentEditableWarning
          role="textbox"
          aria-label="editable"
          tabIndex={0}
        />
      </>,
    );
    for (const name of ["field", "notes", "pick", "editable"]) {
      await user.click(screen.getByLabelText(name));
      await user.keyboard("p");
      expect(level(), name).toBe("off");
    }
  });

  it("is ignored with Ctrl, Alt or Meta held, and for other keys", async () => {
    const user = userEvent.setup();
    renderApp(<Shell />);
    await user.keyboard("{Control>}p{/Control}");
    await user.keyboard("{Alt>}p{/Alt}");
    await user.keyboard("{Meta>}p{/Meta}");
    await user.keyboard("q1 ");
    expect(level()).toBe("off");
    await user.keyboard("p");
    expect(level()).toBe("semi");
  });

  it("ignores a held key's repeats, so holding P moves one step", () => {
    renderApp(<Shell />);
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "p", repeat: true }));
    });
    expect(level()).toBe("off");
  });

  it("stops listening when the shell unmounts", () => {
    const view = renderApp(<Shell />);
    view.unmount();
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "p" }));
    });
    expect(level()).toBe("off");
  });
});
