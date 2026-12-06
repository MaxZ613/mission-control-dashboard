import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Json } from "@/api/__fixtures__/load";
import {
  OVERVIEW,
  presetVersion,
  toWireLayout,
  useEditStore,
  useLayoutNotice,
  useLayoutStore,
  usePresetVersions,
  type Layout,
} from "@/layout";
import { server } from "@/test/server";
import { Shell } from "../Shell";
import { BASE, mockApi, mockLayouts, renderApp, resetStores, stubMedia, unstubMedia } from "../test-utils";

// SS: the sidebar's layout dot means unsaved edits only; the Layouts manager keeps "Edited from the default" and Reset, and
// says when the built-in gained cards the saved copy lacks ("Add new cards").

const WIDE = ["(min-width: 1101px)", "(min-width: 721px)"];
const COLLAPSED = ["(max-width: 1100px)", "(min-width: 721px)"];

const without = (layout: Layout, ...widgets: string[]): Layout => ({
  ...layout,
  items: layout.items.filter((item) => !widgets.includes(item.widget)),
});

interface Sent {
  layouts: {
    id: string;
    items: { id: string; widget: string; x: number; y: number; w: number; h: number }[];
  }[];
}
let sent: Sent[] = [];

beforeEach(() => {
  resetStores();
  mockApi();
  sent = [];
  useEditStore.getState().end();
  useLayoutNotice.setState({ error: null });
});
afterEach(() => {
  useEditStore.getState().end();
  unstubMedia();
});

const nav = () => screen.getByRole("navigation", { name: "Main" });

async function open(saved: Layout[], media: string[] = WIDE) {
  stubMedia(media);
  const user = userEvent.setup();
  renderApp(<Shell />);
  mockLayouts({ version: 2, active: null, layouts: saved.map(toWireLayout) } as Json);
  server.use(
    http.put(`${BASE}/api/layouts`, async ({ request }) => {
      const body = (await request.json()) as Sent;
      sent.push(body);
      return HttpResponse.json(body as never);
    }),
  );
  await waitFor(() => {
    expect(useLayoutStore.getState().layouts[0]?.items).toHaveLength(
      saved[0]?.items.length ?? OVERVIEW.items.length,
    );
  });
  return user;
}

async function manager(user: ReturnType<typeof userEvent.setup>) {
  await waitFor(() => {
    expect(within(nav()).getByRole("button", { name: "Manage layouts" })).toBeEnabled();
  });
  await user.click(within(nav()).getByRole("button", { name: "Manage layouts" }));
  return screen.getByRole("dialog", { name: "Layouts" });
}

const unsavedDots = () => nav().querySelectorAll("[data-unsaved]");

describe("the sidebar's layout dot", () => {
  it("shows only while the layout has unsaved edits, and goes after Done", async () => {
    const user = await open([]);
    const overview = within(nav()).getByRole("button", { name: "Overview" });
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    expect(unsavedDots()).toHaveLength(0); // editing, nothing changed yet
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    expect(unsavedDots()).toHaveLength(1);
    expect(overview).toHaveAccessibleDescription("Unsaved changes");
    expect(within(nav()).getByRole("button", { name: "Focus" })).not.toHaveAccessibleDescription();
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    await waitFor(() => {
      expect(unsavedDots()).toHaveLength(0);
    });
    // saved and edited from the default: still no dot in the sidebar
    expect(within(nav()).getByRole("button", { name: "Overview" })).not.toHaveAccessibleDescription();
    // this first save of the copy recorded the built-in it came from: Weather, which you removed, is not offered back
    expect(usePresetVersions.getState().known["overview"]).toEqual(presetVersion(OVERVIEW));
  });

  it("goes after the edits are discarded", async () => {
    const user = await open([]);
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    expect(unsavedDots()).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard changes" }),
    );
    await waitFor(() => {
      expect(unsavedDots()).toHaveLength(0);
    });
    expect(sent).toHaveLength(0);
  });

  it("collapsed: a saved, edited preset's icon has no dot; unsaved edits bring it, with the description", async () => {
    const copy = without(OVERVIEW, "news");
    await open([copy], COLLAPSED);
    expect(unsavedDots()).toHaveLength(0);
    expect(nav().querySelector("[data-edited]")).toBeNull();
    // (edit mode is driven through its store here: the grid's own controls are covered at full width above)
    act(() => {
      useEditStore.getState().begin("overview", copy.items);
      useEditStore.getState().remove("weather-1");
    });
    expect(unsavedDots()).toHaveLength(1);
    expect(within(nav()).getByRole("button", { name: "Overview" })).toHaveAccessibleDescription(
      "Unsaved changes",
    );
    act(() => {
      useEditStore.getState().end();
    });
    expect(unsavedDots()).toHaveLength(0);
  });
});

describe("the Layouts manager", () => {
  it("keeps 'Edited from the default' for a saved, edited preset", async () => {
    usePresetVersions.getState().record("overview");
    const user = await open([without(OVERVIEW, "news")], COLLAPSED);
    const dialog = await manager(user);
    expect(within(dialog).getByRole("button", { name: "Overview" })).toHaveAccessibleDescription(
      "Edited from the default",
    );
    expect(within(dialog).getByRole("button", { name: "Focus" })).not.toHaveAccessibleDescription();
    // News was removed after the version was recorded: nothing to offer
    expect(within(dialog).queryByText(/The default/)).not.toBeInTheDocument();
  });

  it("a built-in that gained a card: one line, and Add new cards adds only that card and moves nothing", async () => {
    usePresetVersions.setState({ known: { overview: presetVersion(without(OVERVIEW, "git")) } });
    const copy = without(OVERVIEW, "git", "hn"); // Hacker News removed by you, Git added to the built-in since
    const user = await open([copy], COLLAPSED);
    const dialog = await manager(user);
    const line = within(dialog).getByRole("group", { name: "The default has changed: 1 new card" });
    await user.click(within(line).getByRole("button", { name: "Add new cards" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    const saved = sent[0]?.layouts.find((layout) => layout.id === "overview");
    expect(saved?.items.map((item) => item.widget).sort()).toEqual(
      [...copy.items.map((i) => i.widget), "git"].sort(),
    );
    for (const item of copy.items)
      expect(saved?.items.find((i) => i.id === item.id)).toMatchObject({
        x: item.x,
        y: item.y,
        w: item.w,
        h: item.h,
      });
    await waitFor(() => {
      expect(within(dialog).queryByRole("group", { name: /The default/ })).not.toBeInTheDocument();
    });
    expect(usePresetVersions.getState().known["overview"]).toEqual(presetVersion(OVERVIEW));
  });

  it("a copy saved before versions were recorded: 'may have changed', and Keep as is stops the offer", async () => {
    const user = await open([without(OVERVIEW, "git")], COLLAPSED);
    const dialog = await manager(user);
    const line = within(dialog).getByRole("group", {
      name: "The default may have changed: 1 card yours doesn't have",
    });
    await user.click(within(line).getByRole("button", { name: "Keep as is" }));
    expect(within(dialog).queryByRole("group", { name: /The default/ })).not.toBeInTheDocument();
    expect(sent).toHaveLength(0); // nothing about the layout changed
    expect(useLayoutStore.getState().layouts[0]?.items.some((item) => item.widget === "git")).toBe(false);
  });

  it("Reset beside it is the usual Reset: the built-in comes back and the override is removed", async () => {
    const user = await open([without(OVERVIEW, "git")], COLLAPSED);
    const dialog = await manager(user);
    await user.click(within(within(dialog).getByRole("group")).getByRole("button", { name: "Reset" }));
    await waitFor(() => {
      expect(sent.at(-1)?.layouts).toEqual([]);
    });
    expect(useLayoutStore.getState().layouts[0]).toBe(OVERVIEW);
    expect(within(dialog).queryByRole("group")).not.toBeInTheDocument();
    expect(usePresetVersions.getState().known["overview"]).toBeUndefined();
  });

  it("a failed Add new cards keeps the offer and says why", async () => {
    usePresetVersions.setState({ known: { overview: presetVersion(without(OVERVIEW, "git")) } });
    const user = await open([without(OVERVIEW, "git")], COLLAPSED);
    server.use(
      http.put(`${BASE}/api/layouts`, () => HttpResponse.json({ error: "disk_full" }, { status: 500 })),
    );
    const dialog = await manager(user);
    await user.click(within(dialog).getByRole("button", { name: "Add new cards" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Couldn't save your layouts");
    expect(
      within(dialog).getByRole("group", { name: "The default has changed: 1 new card" }),
    ).toBeInTheDocument();
    expect(usePresetVersions.getState().known["overview"]).toEqual(presetVersion(without(OVERVIEW, "git")));
  });

  it("Keep as is moves focus to the preset's own row (the line and its buttons go away)", async () => {
    const user = await open([without(OVERVIEW, "git")], COLLAPSED);
    const dialog = await manager(user);
    await user.click(within(dialog).getByRole("button", { name: "Keep as is" }));
    expect(within(dialog).getByRole("button", { name: "Overview" })).toHaveFocus();
  });

  it("review: a copy saved before versions were recorded, with a card removed and Done: that card is not offered back", async () => {
    const copy = without(OVERVIEW, "git"); // no record; the built-in gained Git since
    const user = await open([copy]);
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    await user.click(within(nav()).getByRole("button", { name: "Options for Overview" }));
    await user.click(screen.getByRole("menuitem", { name: "Manage layouts…" }));
    const dialog = screen.getByRole("dialog", { name: "Layouts" });
    // Git (maybe new) still offered, Weather (just removed) not; the record made by that save came from an old copy, so
    // the line still says "may have changed" (review finding 2)
    expect(
      within(dialog).getByRole("group", { name: "The default may have changed: 1 card yours doesn't have" }),
    ).toBeInTheDocument();
  });

  it("review: a card of the built-in added by hand and removed again is not offered back (review finding 3)", async () => {
    usePresetVersions.setState({ known: { overview: presetVersion(without(OVERVIEW, "git")) } });
    const copy = without(OVERVIEW, "git", "weather"); // made before the built-in gained Git; Weather removed
    const user = await open([copy]);
    // add Git, Done
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    act(() => {
      useEditStore.getState().add("git", { w: 6, h: 6 });
    });
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    // remove Git, Done
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    const git = useEditStore.getState().draft.find((item) => item.widget === "git");
    act(() => {
      useEditStore.getState().remove(git?.id ?? "missing");
    });
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    expect(
      sent[1]?.layouts.find((layout) => layout.id === "overview")?.items.some((i) => i.widget === "git"),
    ).toBe(false);
    // nothing is offered: the menu has no way to the offer, and the record now holds Git
    await user.click(within(nav()).getByRole("button", { name: "Options for Overview" }));
    expect(screen.queryByRole("menuitem", { name: "Manage layouts…" })).not.toBeInTheDocument();
    expect(usePresetVersions.getState().known["overview"]).toContain("git");
  });

  it("review: a failed Reset puts the version record back with the copy", async () => {
    const known = presetVersion(without(OVERVIEW, "git"));
    usePresetVersions.setState({ known: { overview: known } });
    const user = await open([without(OVERVIEW, "git")], COLLAPSED);
    server.use(
      http.put(`${BASE}/api/layouts`, () => HttpResponse.json({ error: "disk_full" }, { status: 500 })),
    );
    const dialog = await manager(user);
    await user.click(within(within(dialog).getByRole("group")).getByRole("button", { name: "Reset" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Couldn't save your layouts");
    await waitFor(() => {
      expect(useLayoutStore.getState().layouts[0]?.items.some((item) => item.widget === "git")).toBe(false);
    });
    expect(usePresetVersions.getState().known["overview"]).toEqual(known);
    expect(
      within(dialog).getByRole("group", { name: "The default has changed: 1 new card" }),
    ).toBeInTheDocument();
  });

  it("the full-width sidebar (no Manage button) opens the manager from the preset's menu; Add new cards there moves nothing (review findings 4, 8)", async () => {
    usePresetVersions.setState({ known: { overview: presetVersion(without(OVERVIEW, "git")) } });
    const copy = without(OVERVIEW, "git");
    const user = await open([copy]);
    expect(within(nav()).queryByRole("button", { name: "Manage layouts" })).not.toBeInTheDocument();
    await user.click(within(nav()).getByRole("button", { name: "Options for Overview" }));
    expect(screen.queryByRole("menuitem", { name: /^Add / })).not.toBeInTheDocument();
    await user.click(screen.getByRole("menuitem", { name: "Manage layouts…" }));
    const dialog = screen.getByRole("dialog", { name: "Layouts" });
    const line = within(dialog).getByRole("group", { name: "The default has changed: 1 new card" });
    await user.click(within(line).getByRole("button", { name: "Add new cards" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    const saved = sent[0]?.layouts.find((layout) => layout.id === "overview");
    expect(saved?.items).toHaveLength(copy.items.length + 1);
    for (const item of copy.items)
      expect(saved?.items.find((i) => i.id === item.id)).toMatchObject({
        widget: item.widget,
        x: item.x,
        y: item.y,
        w: item.w,
        h: item.h,
      });
    expect(saved?.items.find((i) => i.widget === "git")).toMatchObject({ w: 6, h: 6 });
  });

  it("the full-width menu has no Manage layouts item when nothing is offered", async () => {
    usePresetVersions.getState().record("overview");
    const user = await open([without(OVERVIEW, "news")]);
    await user.click(within(nav()).getByRole("button", { name: "Options for Overview" }));
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "Duplicate",
      "Reset to default",
    ]);
  });
});
