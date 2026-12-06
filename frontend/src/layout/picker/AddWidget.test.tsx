import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { WidgetCategory, WidgetDefinition } from "@/widgets/types";
import { MAX_ITEMS } from "../schema";
import { useEditStore } from "../edit/store";
import { AddWidget, matchWidgets, pickerTabs, SEARCH_THRESHOLD } from "./AddWidget";

const fake = (
  id: string,
  title: string,
  description: string,
  w = 4,
  h = 3,
  category: WidgetCategory = "system",
): WidgetDefinition =>
  ({
    id,
    title,
    description,
    category,
    sources: ["system"],
    defaultSize: { w, h },
    minSize: { w: 1, h: 1 },
    privacy: "none",
    Component: () => null,
  }) as unknown as WidgetDefinition;

const FEW = [
  fake("system", "System", "CPU, memory and disks", 5, 4),
  fake("weather", "Weather", "Conditions for a place", 3, 4),
  fake("markets", "Markets", "Prices for your symbols"),
];
const MANY = Array.from({ length: SEARCH_THRESHOLD + 2 }, (_, n) =>
  fake(`w${String(n)}`, `Widget ${String(n)}`, n === 4 ? "Shows ducks" : `Does thing ${String(n)}`),
);

const user = () => userEvent.setup();
const open = async (u: ReturnType<typeof userEvent.setup>) => {
  await u.click(screen.getByRole("button", { name: "Add widget" }));
  return screen.findByRole("dialog", { name: "Add a widget" });
};
const names = (dialog: HTMLElement) =>
  within(dialog)
    .getAllByRole("button")
    .filter((b) => b.hasAttribute("data-card"))
    .map((b) => b.querySelector("span:not([aria-hidden]) span")?.textContent);

beforeEach(() => {
  useEditStore.getState().begin("mine", []);
});
afterEach(() => {
  useEditStore.getState().end();
});

describe("matchWidgets", () => {
  it("keeps the widgets whose title or description holds the query, ignoring case and spaces around it", () => {
    expect(matchWidgets(FEW, "")).toBe(FEW);
    expect(matchWidgets(FEW, "  ").length).toBe(3);
    expect(matchWidgets(FEW, "WEA").map((w) => w.id)).toEqual(["weather"]);
    expect(matchWidgets(FEW, "symbols").map((w) => w.id)).toEqual(["markets"]);
    expect(matchWidgets(FEW, "zzz")).toEqual([]);
  });

  it("copes with a widget that has no description", () => {
    const bare = { ...fake("x", "Plain", "") } as WidgetDefinition;
    delete (bare as { description?: string }).description;
    expect(matchWidgets([bare], "plain")).toHaveLength(1);
    expect(matchWidgets([bare], "nothing")).toHaveLength(0);
  });
});

describe("the Add widget picker", () => {
  it("lists every widget with its title, description and default footprint", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={FEW} />);
    const dialog = await open(u);
    expect(names(dialog)).toEqual(["System", "Weather", "Markets"]);
    const system = within(dialog).getByRole("button", { name: /System/ });
    expect(system).toHaveTextContent("CPU, memory and disks");
    expect(system).toHaveTextContent("5×4 cells");
    expect(within(dialog).getByRole("button", { name: /Weather/ })).toHaveTextContent("3×4 cells");
  });

  it("notes 'On this layout' for a widget that is already there (adding another stays allowed)", async () => {
    useEditStore.getState().begin("mine", [{ id: "weather-1", widget: "weather", x: 0, y: 0, w: 3, h: 4 }]);
    const u = user();
    render(<AddWidget disabled={false} widgets={FEW} />);
    const dialog = await open(u);
    expect(within(dialog).getByRole("button", { name: /Weather/ })).toHaveTextContent("On this layout");
    expect(within(dialog).getByRole("button", { name: /System/ })).not.toHaveTextContent("On this layout");
    await u.click(within(dialog).getByRole("button", { name: /Weather/ }));
    await waitFor(() => {
      expect(useEditStore.getState().draft.filter((i) => i.widget === "weather")).toHaveLength(2);
    });
  });

  it("shows a search only above eight widgets, and it filters by title or description", async () => {
    const u = user();
    const first = render(<AddWidget disabled={false} widgets={FEW} />);
    await open(u);
    expect(screen.queryByRole("searchbox", { name: "Search widgets" })).not.toBeInTheDocument();
    first.unmount();
    useEditStore.getState().end();
    useEditStore.getState().begin("mine", []);

    render(<AddWidget disabled={false} widgets={MANY.slice(0, SEARCH_THRESHOLD)} />);
    await open(u);
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
  });

  it("with more than eight widgets the search filters, says when nothing matches, and starts empty each time", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MANY} />);
    let dialog = await open(u);
    expect(names(dialog)).toHaveLength(MANY.length);
    const search = within(dialog).getByRole("searchbox", { name: "Search widgets" });
    await u.type(search, "ducks");
    expect(names(dialog)).toEqual(["Widget 4"]);
    await u.clear(search);
    await u.type(search, "widget 9");
    expect(names(dialog)).toEqual(["Widget 9"]);
    await u.clear(search);
    await u.type(search, "qqq");
    expect(within(dialog).getByText(/^No widget matches/)).toHaveAttribute("role", "status");
    expect(within(dialog).queryByRole("list")).not.toBeInTheDocument();
    await u.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    dialog = await open(u);
    expect(within(dialog).getByRole("searchbox")).toHaveValue("");
    expect(names(dialog)).toHaveLength(MANY.length);
  });

  it("arrow keys, Home and End move between the cards (one tab stop), and ArrowDown leaves the search for the list", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MANY} />);
    const dialog = await open(u);
    const cards = () =>
      within(dialog)
        .getAllByRole("button")
        .filter((b) => b.hasAttribute("data-card"));
    expect(cards().filter((c) => c.tabIndex === 0)).toHaveLength(1);
    within(dialog).getByRole("searchbox").focus();
    await u.keyboard("{ArrowDown}");
    expect(cards()[0]).toHaveFocus();
    await u.keyboard("{ArrowDown}");
    expect(cards()[1]).toHaveFocus();
    expect(cards()[1]?.tabIndex).toBe(0);
    expect(cards()[0]?.tabIndex).toBe(-1);
    await u.keyboard("{ArrowUp}{ArrowUp}");
    expect(within(dialog).getByRole("searchbox")).toHaveFocus();
    await u.keyboard("{ArrowDown}{End}");
    expect(cards().at(-1)).toHaveFocus();
    await u.keyboard("{ArrowDown}");
    expect(cards().at(-1)).toHaveFocus();
    await u.keyboard("{Home}");
    expect(cards()[0]).toHaveFocus();
  });

  it("Enter on a card adds that widget at its default size and closes the dialog", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={FEW} />);
    const dialog = await open(u);
    const cards = within(dialog)
      .getAllByRole("button")
      .filter((b) => b.hasAttribute("data-card"));
    cards[0]?.focus();
    await u.keyboard("{ArrowDown}{Enter}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    await waitFor(() => {
      expect(useEditStore.getState().draft).toHaveLength(1);
    });
    expect(useEditStore.getState().draft[0]).toMatchObject({ widget: "weather", x: 0, y: 0, w: 3, h: 4 });
    expect(useEditStore.getState().added?.id).toBe(useEditStore.getState().draft[0]?.id);
    expect(useEditStore.getState().announcement.text).toBe("Weather added at column 1, row 1");
  });

  it("Escape closes it without adding, and focus goes back to the Add widget button", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={FEW} />);
    await open(u);
    await u.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Add widget" })).toHaveFocus();
    expect(useEditStore.getState().draft).toEqual([]);
    expect(useEditStore.getState().added).toBeNull();
  });

  it("Close does the same, and the button is off while the edit bar is busy", async () => {
    const u = user();
    const view = render(<AddWidget disabled={false} widgets={FEW} />);
    const dialog = await open(u);
    await u.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(useEditStore.getState().draft).toEqual([]);
    view.rerender(<AddWidget disabled widgets={FEW} />);
    expect(screen.getByRole("button", { name: "Add widget" })).toBeDisabled();
  });

  it("a full layout says so and adds nothing", async () => {
    const many = Array.from({ length: MAX_ITEMS }, (_, n) => ({
      id: `n-${String(n)}`,
      widget: "news",
      x: n % 12,
      y: Math.floor(n / 12),
      w: 1,
      h: 1,
    }));
    useEditStore.getState().begin("full", many);
    const u = user();
    render(<AddWidget disabled={false} widgets={FEW} />);
    const dialog = await open(u);
    expect(dialog).toHaveTextContent(/most cards it can/);
    await u.click(within(dialog).getByRole("button", { name: /System/ }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(useEditStore.getState().draft).toHaveLength(MAX_ITEMS);
  });

  it("the shipped widgets all appear when no list is given (the registry is the source)", async () => {
    const u = user();
    render(<AddWidget disabled={false} />);
    const dialog = await open(u);
    expect(names(dialog)).toEqual(
      expect.arrayContaining([
        "System",
        "Weather",
        "Markets",
        "Deadlines",
        "Hacker News",
        "Agents",
        "Agent usage",
        "Needs attention",
      ]),
    );
    expect(names(dialog)).toHaveLength(16); // wi-e: Stage progress; wi-d: Build and test health; wi-c: Git and projects; C8: Quick launch pad, AI spend and limits, Overnight report
  });
});

// wi-j4: ten widgets (so the search shows) in three categories, with none in Markets and news, which gets no tab.
const MIXED = [
  fake("a-board", "Agent board", "Live runs", 4, 3, "agents"),
  fake("deadlines", "Deadlines", "Tasks due", 3, 4, "projects"),
  fake("s-clock", "Clock", "The time", 2, 2, "system"),
  fake("a-spend", "Spend", "AI cost today", 4, 3, "agents"),
  fake("git", "Git", "Branches and changes", 4, 3, "projects"),
  fake("s-disk", "Disk", "Free space", 3, 2, "system"),
  fake("log", "Log", "Pipeline lines", 12, 4, "projects"),
  fake("s-ducks", "Pond", "Shows ducks", 3, 2, "system"),
  fake("s-system", "System", "CPU and memory", 5, 4, "system"),
  fake("s-weather", "Weather", "Conditions", 3, 4, "system"),
];
const MIXED_TITLES = MIXED.map((w) => w.title);
const tabsOf = (dialog: HTMLElement) => within(dialog).getAllByRole("tab");
const tab = (dialog: HTMLElement, name: RegExp) => within(dialog).getByRole("tab", { name });
/** The picker's polite live region (always mounted, first in order; the no-match text is a second status). */
const live = (dialog: HTMLElement) => within(dialog).getAllByRole("status")[0];
const selectedTab = (dialog: HTMLElement) =>
  tabsOf(dialog).filter((t) => t.getAttribute("aria-selected") === "true");

describe("pickerTabs (wi-j4)", () => {
  it("puts All first with every widget, then each category that has one, in the fixed order, with its count", () => {
    expect(pickerTabs(MIXED)).toEqual([
      { tab: "all", name: "All", count: 10 },
      { tab: "agents", name: "Agents", count: 2 },
      { tab: "projects", name: "Projects", count: 3 },
      { tab: "system", name: "System", count: 5 },
    ]);
    expect(pickerTabs([])).toEqual([{ tab: "all", name: "All", count: 0 }]);
    expect(pickerTabs([fake("n", "News", "Headlines", 4, 2, "markets-news")]).map((t) => t.name)).toEqual([
      "All",
      "Markets and news",
    ]);
  });
});

describe("the picker's category tabs (wi-j4)", () => {
  it("shows All and the categories in order, with counts in the names, and opens on All with today's flat list", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    expect(within(dialog).getByRole("tablist", { name: "Widget categories" })).toBeInTheDocument();
    expect(tabsOf(dialog).map((t) => t.textContent)).toEqual([
      "All 10 widgets",
      "Agents 2 widgets",
      "Projects 3 widgets",
      "System 5 widgets",
    ]);
    // the visible text is the name and count; "widgets" is for a screen reader only (the name holds the visible label)
    expect(tab(dialog, /^Agents/)).toHaveAccessibleName("Agents 2 widgets");
    expect(within(dialog).queryByRole("tab", { name: /Markets/ })).not.toBeInTheDocument();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(names(dialog)).toEqual(MIXED_TITLES);
    // focus on open is where it was before the tabs: the search box
    expect(within(dialog).getByRole("searchbox", { name: "Search widgets" })).toHaveFocus();
  });

  it("a single widget's tab says 'widget', not 'widgets'", async () => {
    const u = user();
    render(
      <AddWidget disabled={false} widgets={[...FEW, fake("n", "News", "Headlines", 4, 2, "markets-news")]} />,
    );
    const dialog = await open(u);
    expect(tab(dialog, /^Markets and news/)).toHaveAccessibleName("Markets and news 1 widget");
  });

  it("choosing a tab filters the list to its category; the panel is labelled by it and every tab controls the panel", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    const panel = within(dialog).getByRole("tabpanel");
    for (const t of tabsOf(dialog)) expect(t).toHaveAttribute("aria-controls", panel.id);
    expect(panel).toHaveAttribute("aria-labelledby", tab(dialog, /^All/).id);
    expect(panel).toHaveAccessibleName("All 10 widgets");

    await u.click(tab(dialog, /^Projects/));
    expect(names(dialog)).toEqual(["Deadlines", "Git", "Log"]);
    expect(within(dialog).getByRole("tabpanel")).toHaveAccessibleName("Projects 3 widgets");
    expect(tab(dialog, /^Projects/)).toHaveAttribute("aria-selected", "true");
    expect(tab(dialog, /^All/)).toHaveAttribute("aria-selected", "false");
    // roving tabindex: only the chosen tab is a tab stop
    expect(tabsOf(dialog).map((t) => t.tabIndex)).toEqual([-1, -1, 0, -1]);

    await u.click(tab(dialog, /^Agents/));
    expect(names(dialog)).toEqual(["Agent board", "Spend"]);
    await u.click(tab(dialog, /^All/));
    expect(names(dialog)).toEqual(MIXED_TITLES);
  });

  it("Left, Right, Home and End move between the tabs and choose them (wrapping); Up and Down do nothing there", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    tab(dialog, /^All/).focus();
    await u.keyboard("{ArrowRight}");
    expect(tab(dialog, /^Agents/)).toHaveFocus();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^Agents/)]);
    expect(names(dialog)).toEqual(["Agent board", "Spend"]);
    await u.keyboard("{ArrowRight}{ArrowRight}");
    expect(tab(dialog, /^System/)).toHaveFocus();
    await u.keyboard("{ArrowRight}");
    expect(tab(dialog, /^All/)).toHaveFocus(); // wraps
    await u.keyboard("{ArrowLeft}");
    expect(tab(dialog, /^System/)).toHaveFocus(); // wraps back
    expect(names(dialog)).toEqual(["Clock", "Disk", "Pond", "System", "Weather"]);
    await u.keyboard("{Home}");
    expect(tab(dialog, /^All/)).toHaveFocus();
    await u.keyboard("{End}");
    expect(tab(dialog, /^System/)).toHaveFocus();
    expect(tab(dialog, /^System/).tabIndex).toBe(0);
    await u.keyboard("{ArrowDown}{ArrowUp}");
    expect(tab(dialog, /^System/)).toHaveFocus();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^System/)]);
    await u.keyboard("{Shift>}{ArrowLeft}{/Shift}"); // a modifier held: not a tab move (as SettingsView)
    expect(tab(dialog, /^System/)).toHaveFocus();
  });

  it("Tab goes from the tablist into the search box, then the chosen tab's cards; Up and Down move there and Enter adds", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    tab(dialog, /^All/).focus();
    await u.keyboard("{End}{ArrowLeft}"); // Projects
    await u.tab();
    expect(within(dialog).getByRole("searchbox")).toHaveFocus();
    await u.tab();
    const cards = () =>
      within(dialog)
        .getAllByRole("button")
        .filter((b) => b.hasAttribute("data-card"));
    expect(cards()[0]).toHaveFocus();
    expect(cards()[0]).toHaveTextContent("Deadlines");
    await u.keyboard("{ArrowDown}{ArrowDown}");
    expect(cards()[2]).toHaveFocus();
    await u.keyboard("{ArrowUp}");
    expect(cards()[1]).toHaveFocus();
    await u.keyboard("{Enter}");
    await waitFor(() => {
      expect(useEditStore.getState().draft).toHaveLength(1);
    });
    expect(useEditStore.getState().draft[0]).toMatchObject({ widget: "git", w: 4, h: 3 });
  });

  it("without a search box, focus opens on the first card and Tab goes from the tablist to the cards", async () => {
    const u = user();
    const few = [...FEW.slice(0, 2), fake("d", "Deadlines", "Tasks", 3, 4, "projects")];
    render(<AddWidget disabled={false} widgets={few} />);
    const dialog = await open(u);
    const first = () =>
      within(dialog)
        .getAllByRole("button")
        .find((b) => b.hasAttribute("data-card"));
    expect(first()).toHaveFocus();
    expect(first()).toHaveTextContent("System");
    tab(dialog, /^All/).focus();
    await u.keyboard("{ArrowRight}"); // Projects (no Agents widget here)
    expect(tab(dialog, /^Projects/)).toHaveFocus();
    await u.tab();
    expect(first()).toHaveFocus();
    expect(first()).toHaveTextContent("Deadlines");
  });

  it("from a category tab the search looks through every widget, shows All as chosen, and clearing goes back to the tab", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.click(tab(dialog, /^Projects/));
    const search = within(dialog).getByRole("searchbox", { name: "Search widgets" });
    await u.type(search, "ducks"); // a System widget, found from the Projects tab
    expect(names(dialog)).toEqual(["Pond"]);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(within(dialog).getByRole("tabpanel")).toHaveAccessibleName("All 10 widgets");
    expect(dialog).toHaveTextContent("Searching every widget. Clear the search to go back to Projects.");
    await u.clear(search);
    expect(dialog).not.toHaveTextContent("Searching every widget");
    await u.type(search, "s");
    expect(names(dialog)).toEqual(
      MIXED.filter((w) => `${w.title} ${w.description ?? ""}`.toLowerCase().includes("s")).map(
        (w) => w.title,
      ),
    );
    await u.clear(search);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^Projects/)]);
    expect(names(dialog)).toEqual(["Deadlines", "Git", "Log"]);
    await u.type(search, "   ");
    expect(names(dialog)).toEqual(["Deadlines", "Git", "Log"]); // spaces alone are no search
  });

  it("searching from All says nothing about going back (there is no other tab to return to)", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.type(within(dialog).getByRole("searchbox"), "git");
    expect(names(dialog)).toEqual(["Git"]);
    expect(dialog).not.toHaveTextContent("Searching every widget");
  });

  it("a new tab starts at its first card, whatever card was reached on the last one", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    const cards = () =>
      within(dialog)
        .getAllByRole("button")
        .filter((b) => b.hasAttribute("data-card"));
    await u.keyboard("{ArrowDown}{End}");
    expect(cards().at(-1)).toHaveFocus();
    await u.click(tab(dialog, /^Projects/));
    expect(cards().filter((c) => c.tabIndex === 0)).toEqual([cards()[0]]);
    expect(cards()[0]).toHaveTextContent("Deadlines");
  });

  it("a chosen tab whose widgets have gone falls back to All", async () => {
    const u = user();
    const view = render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.click(tab(dialog, /^Projects/));
    const noProjects = MIXED.filter((w) => w.category !== "projects");
    view.rerender(<AddWidget disabled={false} widgets={noProjects} />);
    expect(within(dialog).queryByRole("tab", { name: /^Projects/ })).not.toBeInTheDocument();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(names(dialog)).toEqual(noProjects.map((w) => w.title));
  });

  it("says when nothing matches from any tab, and choosing a category while searching ends the search", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.click(tab(dialog, /^Agents/));
    const search = within(dialog).getByRole("searchbox");
    await u.type(search, "qqq");
    expect(within(dialog).getByText("No widget matches “qqq”.")).toHaveAttribute("role", "status");
    expect(within(dialog).queryByRole("list")).not.toBeInTheDocument();
    expect(within(dialog).getByRole("tabpanel")).toContainElement(
      within(dialog).getByText(/^No widget matches/),
    );
    // no card to focus: the panel itself is the Tab stop after the search box
    expect(within(dialog).getByRole("tabpanel").tabIndex).toBe(0);
    await u.tab();
    expect(within(dialog).getByRole("tabpanel")).toHaveFocus();
    await u.click(tab(dialog, /^All/)); // All keeps the search
    expect(search).toHaveValue("qqq");
    await u.click(tab(dialog, /^System/));
    expect(search).toHaveValue("");
    expect(names(dialog)).toEqual(["Clock", "Disk", "Pond", "System", "Weather"]);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^System/)]);
  });

  it("goes back to All, with an empty search, every time it opens", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    let dialog = await open(u);
    await u.click(tab(dialog, /^Projects/));
    await u.type(within(dialog).getByRole("searchbox"), "git");
    await u.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    dialog = await open(u);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(within(dialog).getByRole("searchbox")).toHaveValue("");
    expect(names(dialog)).toEqual(MIXED_TITLES);

    // and when the last visit ended on a tab with no search at all
    await u.click(tab(dialog, /^Agents/));
    await u.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    dialog = await open(u);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(names(dialog)).toEqual(MIXED_TITLES);
  });

  it("in a category tab, 'On this layout' shows and a full layout still adds nothing", async () => {
    useEditStore.getState().begin("mine", [{ id: "git-1", widget: "git", x: 0, y: 0, w: 4, h: 3 }]);
    const u = user();
    const view = render(<AddWidget disabled={false} widgets={MIXED} />);
    let dialog = await open(u);
    await u.click(tab(dialog, /^Projects/));
    expect(within(dialog).getByRole("button", { name: /^Git/ })).toHaveTextContent("On this layout");
    expect(within(dialog).getByRole("button", { name: /^Log/ })).not.toHaveTextContent("On this layout");
    await u.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    view.unmount();

    const many = Array.from({ length: MAX_ITEMS }, (_, n) => ({
      id: `n-${String(n)}`,
      widget: "news",
      x: n % 12,
      y: Math.floor(n / 12),
      w: 1,
      h: 1,
    }));
    useEditStore.getState().begin("full", many);
    render(<AddWidget disabled={false} widgets={MIXED} />);
    dialog = await open(u);
    await u.click(tab(dialog, /^System/));
    expect(dialog).toHaveTextContent(/most cards it can/);
    const clock = within(dialog).getByRole("button", { name: /^Clock/ });
    expect(clock).toHaveAttribute("aria-disabled", "true");
    await u.click(clock);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(useEditStore.getState().draft).toHaveLength(MAX_ITEMS);
  });

  it("second review: typing from a category tab is announced politely (the hint is heard once, from the live region)", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    expect(live(dialog)).toHaveTextContent(/^$/);
    await u.type(within(dialog).getByRole("searchbox"), "git"); // from All: nothing to go back to, nothing said
    expect(live(dialog)).toHaveTextContent(/^$/);
    await u.clear(within(dialog).getByRole("searchbox"));
    await u.click(tab(dialog, /^Projects/));
    await u.type(within(dialog).getByRole("searchbox"), "duck");
    expect(live(dialog)).toHaveTextContent(
      "Searching every widget. Clear the search to go back to Projects.",
    );
    expect(live(dialog)).toHaveAttribute("role", "status");
    // the visible copy is hidden from assistive tech, so it is not read twice
    const visible = within(dialog).getByText(
      "Searching every widget. Clear the search to go back to Projects.",
      {
        ignore: '[role="status"]',
      },
    );
    expect(visible).toHaveAttribute("aria-hidden", "true");
    await u.clear(within(dialog).getByRole("searchbox"));
    expect(live(dialog)).toHaveTextContent(/^$/);
  });

  it("second review: an arrow key on a tab during a search moves like a click and ends the search, saying so", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    const search = within(dialog).getByRole("searchbox");
    await u.type(search, "git");
    tab(dialog, /^All/).focus(); // the chosen tab while searching
    await u.keyboard("{ArrowRight}");
    expect(tab(dialog, /^Agents/)).toHaveFocus();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^Agents/)]);
    expect(search).toHaveValue("");
    expect(names(dialog)).toEqual(["Agent board", "Spend"]);
    expect(live(dialog)).toHaveTextContent("Search cleared. Showing Agents.");
    // moving on without a search says nothing more; typing again replaces the message
    await u.keyboard("{ArrowRight}");
    expect(live(dialog)).toHaveTextContent(/^$/);
    await u.type(search, "x");
    expect(live(dialog)).toHaveTextContent(
      "Searching every widget. Clear the search to go back to Projects.",
    );
    // a click does the same
    await u.click(tab(dialog, /^System/));
    expect(search).toHaveValue("");
    expect(live(dialog)).toHaveTextContent("Search cleared. Showing System.");
    // and the message is gone when the picker opens again
    await u.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(live(await open(u))).toHaveTextContent(/^$/);
  });

  it("second review: a tab that went away is forgotten, so it does not come back when its widgets return", async () => {
    const u = user();
    const view = render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.click(tab(dialog, /^Projects/));
    view.rerender(<AddWidget disabled={false} widgets={MIXED.filter((w) => w.category !== "projects")} />);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    view.rerender(<AddWidget disabled={false} widgets={MIXED} />);
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^All/)]);
    expect(names(dialog)).toEqual(MIXED_TITLES);
  });

  it("second review: Up on the first card of a category tab goes back to the search box", async () => {
    const u = user();
    render(<AddWidget disabled={false} widgets={MIXED} />);
    const dialog = await open(u);
    await u.click(tab(dialog, /^System/));
    await u.click(within(dialog).getByRole("searchbox"));
    await u.keyboard("{ArrowDown}");
    const first = within(dialog)
      .getAllByRole("button")
      .find((b) => b.hasAttribute("data-card"));
    expect(first).toHaveFocus();
    expect(first).toHaveTextContent("Clock");
    await u.keyboard("{ArrowUp}");
    expect(within(dialog).getByRole("searchbox")).toHaveFocus();
    expect(selectedTab(dialog)).toEqual([tab(dialog, /^System/)]);
  });

  it("the shipped widgets give All 16 and the four categories their counts", async () => {
    const u = user();
    render(<AddWidget disabled={false} />);
    const dialog = await open(u);
    expect(tabsOf(dialog).map((t) => t.textContent)).toEqual([
      "All 16 widgets",
      "Agents 6 widgets",
      "Projects 5 widgets",
      "Markets and news 3 widgets",
      "System 2 widgets",
    ]);
  });
});
