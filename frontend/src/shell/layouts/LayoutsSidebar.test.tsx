import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OVERVIEW, toWireLayout, useLayoutNotice, useLayoutStore, type Layout } from "@/layout";
import type { Json } from "@/api/__fixtures__/load";
import { server } from "@/test/server";
import { Shell } from "../Shell";
import { BASE, mockApi, mockLayouts, renderApp, resetStores, stubMedia, unstubMedia } from "../test-utils";

const mine = (id: string, name: string): Layout => ({
  id,
  name,
  hint: "Yours",
  version: 2,
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
});
const document = (layouts: Layout[], active: string | null = null) => ({
  version: 2,
  active,
  layouts: layouts.map(toWireLayout),
});

interface Sent {
  active: string | null;
  layouts: { id: string; name: string }[];
}
let sent: Sent[] = [];
let failing = false;

/** Serves the layouts document and records every PUT; `failing` makes the PUTs answer 500. */
function serve(saved: Layout[], active: string | null = null): void {
  mockLayouts(document(saved, active) as Json);
  server.use(
    http.put(`${BASE}/api/layouts`, async ({ request }) => {
      if (failing) return HttpResponse.json({ error: "disk_full" }, { status: 500 });
      const body = (await request.json()) as Sent;
      sent.push(body);
      return HttpResponse.json(body as never);
    }),
  );
}

beforeEach(() => {
  resetStores();
  mockApi();
  sent = [];
  failing = false;
  useLayoutNotice.setState({ error: null });
});
afterEach(() => {
  unstubMedia();
  vi.useRealTimers();
});

const nav = () => screen.getByRole("navigation", { name: "Main" });
async function open(...layouts: Layout[]) {
  const user = userEvent.setup();
  renderApp(<Shell />);
  serve(layouts);
  // the backend's layouts have loaded when the New layout button is enabled
  await waitFor(() => {
    expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
  });
  return user;
}
const optionsOf = (name: string) => within(nav()).getByRole("button", { name: `Options for ${name}` });
const menuItems = () => screen.getAllByRole("menuitem").map((item) => item.textContent);
const names = () => useLayoutStore.getState().layouts.map((layout) => layout.name);

describe("a layout of yours that has the Agents preset's id (made before the preset existed, review S3)", () => {
  it("the sidebar's Agents entry opens the Agents page (its grid is the preset), and yours is listed once under its new id", async () => {
    const user = await open(mine("agents", "Agents"), mine("b", "Beta"));
    const labels = within(nav())
      .getAllByRole("button")
      .map((button) => button.getAttribute("aria-label") ?? button.textContent)
      .filter((label) => !label.startsWith("Options for"));
    expect(labels).toEqual(["Overview", "Focus", "Markets", "Agents", "Beta", "New layout", "Agents"]);
    expect(within(nav()).getAllByRole("button", { name: "Options for Agents" })).toHaveLength(1);
    const ids = useLayoutStore.getState().layouts.map((layout) => layout.id);
    expect(ids.filter((id) => id.startsWith("agents"))).toEqual(["agents", "agents-2"]);

    const [yours, entry] = within(nav()).getAllByRole("button", { name: /^Agents/ });
    await user.click(entry as HTMLElement);
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Needs you" })).toBeInTheDocument(); // B6a: the Agents page
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    expect(useLayoutStore.getState().activeId).toBe("agents");
    expect(screen.getByRole("region", { name: "Needs attention" })).toBeInTheDocument(); // the preset's widgets
    await user.click(yours as HTMLElement);
    expect(useLayoutStore.getState().activeId).toBe("agents-2");
    expect(screen.queryByRole("region", { name: "Needs attention" })).not.toBeInTheDocument();
  });

  it("the next save writes yours under the new id and drops the old entry (no copy comes back on reload)", async () => {
    const user = await open(mine("agents", "Agents"), mine("b", "Beta"));
    await user.click(optionsOf("Beta"));
    await user.click(screen.getByRole("menuitem", { name: "Move up" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.layouts.map((layout) => layout.id)).toEqual(["b", "agents-2"]);
  });
});

describe("the layouts list", () => {
  it("shows the presets under Layouts, then your layouts in saved order, then New layout", async () => {
    await open(mine("b", "Beta"), mine("a", "Alpha"));
    const buttons = within(nav())
      .getAllByRole("button")
      .map((button) => button.getAttribute("aria-label") ?? button.textContent);
    expect(buttons.filter((label) => !label.startsWith("Options for"))).toEqual([
      "Overview",
      "Focus",
      "Markets",
      "Beta",
      "Alpha",
      "New layout",
      "Agents",
    ]);
    expect(within(nav()).getByText("Layouts")).toBeInTheDocument();
    expect(within(nav()).getByText("Your layouts")).toBeInTheDocument();
  });

  it("offers Rename, Duplicate, Move up, Move down and Delete for yours; Duplicate only for an unedited preset", async () => {
    const user = await open(mine("a", "Alpha"), mine("b", "Beta"));
    await user.click(optionsOf("Alpha"));
    expect(menuItems()).toEqual(["Rename", "Duplicate", "Move up", "Move down", "Delete"]);
    expect(screen.getByRole("menuitem", { name: "Move up" })).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Escape}");
    await user.click(optionsOf("Beta"));
    expect(screen.getByRole("menuitem", { name: "Move down" })).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Escape}");
    await user.click(optionsOf("Focus"));
    expect(menuItems()).toEqual(["Duplicate"]);
  });

  it("SS: a saved, edited preset has no dot in the sidebar (only unsaved edits do) and offers Reset, which removes the override", async () => {
    const edited: Layout = { ...OVERVIEW, items: OVERVIEW.items.slice(1) };
    const user = await open(edited);
    const button = within(nav()).getByRole("button", { name: "Overview" });
    expect(button).not.toHaveAccessibleDescription();
    expect(nav().querySelector("[data-edited], [data-unsaved]")).toBeNull();
    // saved before versions were recorded, it lacks a built-in card: the full-width sidebar offers it from the menu
    await user.click(optionsOf("Overview"));
    expect(menuItems()).toEqual(["Duplicate", "Reset to default", "Manage layouts…"]);
    await user.click(screen.getByRole("menuitem", { name: "Reset to default" }));
    expect(useLayoutStore.getState().layouts[0]?.items).toHaveLength(OVERVIEW.items.length);
    expect(within(nav()).getByRole("button", { name: "Overview" })).not.toHaveAccessibleDescription();
    await waitFor(() => {
      expect(sent.at(-1)?.layouts).toEqual([]);
    });
  });
});

describe("New layout", () => {
  it("asks for a name and says what is wrong, without saving", async () => {
    const user = await open(mine("a", "Alpha"));
    await user.click(within(nav()).getByRole("button", { name: "New layout" }));
    const dialog = screen.getByRole("dialog", { name: "New layout" });
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Enter a name.");
    await user.type(within(dialog).getByRole("textbox", { name: "Name" }), "alpha");
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(within(dialog).getByRole("alert")).toHaveTextContent("A layout with this name already exists.");
    expect(sent).toHaveLength(0);
    await user.clear(within(dialog).getByRole("textbox", { name: "Name" }));
    await user.type(within(dialog).getByRole("textbox", { name: "Name" }), "x".repeat(61));
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(within(dialog).getByRole("alert")).toHaveTextContent("60 characters");
  });

  it("starts from the current layout by default, switches to the new one, and saves it as the active layout", async () => {
    const user = await open();
    await user.click(within(nav()).getByRole("button", { name: "New layout" }));
    const dialog = screen.getByRole("dialog", { name: "New layout" });
    expect(within(dialog).getByRole("radio", { name: "Current layout (Overview)" })).toBeChecked();
    await user.type(within(dialog).getByRole("textbox", { name: "Name" }), "Morning");
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Morning" })).toBeInTheDocument();
    expect(useLayoutStore.getState().layouts.at(-1)?.items).toHaveLength(OVERVIEW.items.length);
    expect(within(nav()).getByRole("button", { name: "Morning" })).toHaveAttribute("aria-current", "page");
    await waitFor(() => {
      expect(sent.at(-1)).toMatchObject({ active: "morning", layouts: [{ id: "morning", name: "Morning" }] });
    });
  });

  it("can start blank, and Cancel closes it", async () => {
    const user = await open();
    await user.click(within(nav()).getByRole("button", { name: "New layout" }));
    const dialog = screen.getByRole("dialog", { name: "New layout" });
    await user.click(within(dialog).getByRole("radio", { name: "Blank" }));
    await user.type(within(dialog).getByRole("textbox", { name: "Name" }), "Empty");
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(useLayoutStore.getState().layouts.at(-1)?.items).toEqual([]);
    await user.click(within(nav()).getByRole("button", { name: "New layout" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(within(nav()).getByRole("button", { name: "New layout" })).toHaveFocus();
    });
  });
});

describe("Rename", () => {
  it("Enter saves, and focus goes back to the row", async () => {
    const user = await open(mine("a", "Alpha"));
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    const field = screen.getByRole("textbox", { name: "Name of Alpha" });
    expect(field).toHaveFocus();
    await user.clear(field);
    await user.type(field, "Omega{Enter}");
    expect(names()).toContain("Omega");
    expect(within(nav()).getByRole("button", { name: "Omega" })).toHaveFocus();
    await waitFor(() => {
      expect(sent.at(-1)?.layouts[0]?.name).toBe("Omega");
    });
  });

  it("Escape cancels and saves nothing", async () => {
    const user = await open(mine("a", "Alpha"));
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    await user.type(screen.getByRole("textbox", { name: "Name of Alpha" }), "zzz{Escape}");
    expect(names()).toContain("Alpha");
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(within(nav()).getByRole("button", { name: "Alpha" })).toHaveFocus();
    expect(sent).toHaveLength(0);
  });

  it("a taken name stays open with the reason", async () => {
    const user = await open(mine("a", "Alpha"), mine("b", "Beta"));
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    const field = screen.getByRole("textbox", { name: "Name of Alpha" });
    await user.clear(field);
    await user.type(field, "beta{Enter}");
    expect(screen.getByRole("alert")).toHaveTextContent("already exists");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(names()).toContain("Alpha");
  });

  it("leaving the field with a new valid name saves it; with an invalid one it is dropped", async () => {
    const user = await open(mine("a", "Alpha"));
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    const field = screen.getByRole("textbox", { name: "Name of Alpha" });
    await user.clear(field);
    await user.type(field, "Beta");
    await user.tab();
    expect(names()).toContain("Beta");
    await user.click(optionsOf("Beta"));
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    await user.clear(screen.getByRole("textbox", { name: "Name of Beta" }));
    await user.tab();
    expect(names()).toContain("Beta");
  });
});

describe("Duplicate", () => {
  it("copies a preset into your layouts and switches to the copy", async () => {
    const user = await open();
    await user.click(optionsOf("Focus"));
    await user.click(screen.getByRole("menuitem", { name: "Duplicate" }));
    expect(screen.getByRole("heading", { level: 1, name: "Focus copy" })).toBeInTheDocument();
    expect(names().slice(4)).toEqual(["Focus copy"]);
    await waitFor(() => {
      expect(sent.at(-1)?.layouts.map((l) => l.name)).toEqual(["Focus copy"]);
    });
  });
});

describe("Delete and Undo", () => {
  it("deletes at once, announces it with an Undo, and Undo puts everything back", async () => {
    const user = await open(mine("a", "Alpha"), mine("b", "Beta"), mine("c", "Gamma"));
    await user.click(within(nav()).getByRole("button", { name: "Beta" }));
    await user.click(optionsOf("Beta"));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(names().slice(4)).toEqual(["Alpha", "Gamma"]);
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Layout changes" })).toHaveTextContent("Deleted “Beta”");
    // keyboard focus moves to the next row
    expect(within(nav()).getByRole("button", { name: "Gamma" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(names().slice(4)).toEqual(["Alpha", "Beta", "Gamma"]);
    expect(screen.getByRole("heading", { level: 1, name: "Beta" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
    expect(within(nav()).getByRole("button", { name: "Beta" })).toHaveFocus();
    await waitFor(() => {
      expect(sent.at(-1)?.layouts.map((l) => l.id)).toEqual(["a", "b", "c"]);
      expect(sent.at(-1)?.active).toBe("b");
    });
  });

  it("the Undo bar goes away after 6 seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: (ms) => vi.advanceTimersByTime(ms) });
    renderApp(<Shell />);
    serve([mine("a", "Alpha")]);
    await waitFor(() => {
      expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
    });
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(5900);
    });
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
    // with nothing left to take focus, it lands on New layout
    expect(names().slice(4)).toEqual([]);
  });

  it("the last layout deleted leaves focus on New layout", async () => {
    const user = await open(mine("a", "Alpha"));
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(within(nav()).getByRole("button", { name: "New layout" })).toHaveFocus();
  });
});

describe("Reorder", () => {
  it("Move up and Move down change the order and save it", async () => {
    const user = await open(mine("a", "Alpha"), mine("b", "Beta"), mine("c", "Gamma"));
    await user.click(optionsOf("Gamma"));
    await user.click(screen.getByRole("menuitem", { name: "Move up" }));
    expect(names().slice(4)).toEqual(["Alpha", "Gamma", "Beta"]);
    await waitFor(() => {
      expect(sent.at(-1)?.layouts.map((l) => l.id)).toEqual(["a", "c", "b"]);
    });
    expect(optionsOf("Gamma")).toHaveFocus();
    await user.click(optionsOf("Alpha"));
    await user.click(screen.getByRole("menuitem", { name: "Move down" }));
    expect(names().slice(4)).toEqual(["Gamma", "Alpha", "Beta"]);
  });
});

describe("a failed save", () => {
  it("rolls the change back and says so near the sidebar", async () => {
    const user = await open();
    failing = true;
    await user.click(optionsOf("Focus"));
    await user.click(screen.getByRole("menuitem", { name: "Duplicate" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Couldn't save your layouts/);
    expect(alert).toHaveTextContent(/undone/);
    expect(names()).toEqual(["Overview", "Focus", "Markets", "Agents"]);
    await user.click(within(alert).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("collapsed sidebar and top bar", () => {
  it("collapsed: your layouts are icon buttons with their names; Manage layouts opens the full list with the menus", async () => {
    stubMedia(["(max-width: 1100px)"]);
    const user = userEvent.setup();
    renderApp(<Shell />);
    serve([mine("a", "Alpha")]);
    await waitFor(() => {
      expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
    });
    expect(within(nav()).getByRole("button", { name: "Alpha" })).toBeInTheDocument();
    expect(within(nav()).queryByRole("button", { name: /^Options for/ })).not.toBeInTheDocument();
    await user.click(within(nav()).getByRole("button", { name: "Manage layouts" }));
    const dialog = screen.getByRole("dialog", { name: "Layouts" });
    await user.click(within(dialog).getByRole("button", { name: "Options for Alpha" }));
    expect(menuItems()).toEqual(["Rename", "Duplicate", "Move up", "Move down", "Delete"]);
    await user.click(screen.getByRole("menuitem", { name: "Duplicate" }));
    expect(names().slice(4)).toEqual(["Alpha", "Alpha copy"]);
    await user.click(within(dialog).getByRole("button", { name: "Alpha copy" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Alpha copy" })).toBeInTheDocument();
  });

  it("collapsed: New layout opens the dialog", async () => {
    stubMedia(["(max-width: 1100px)"]);
    const user = userEvent.setup();
    renderApp(<Shell />);
    serve([]);
    await waitFor(() => {
      expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
    });
    await user.click(within(nav()).getByRole("button", { name: "New layout" }));
    expect(screen.getByRole("dialog", { name: "New layout" })).toBeInTheDocument();
  });

  it("top bar: the menu lists yours and opens New layout and Manage layouts", async () => {
    stubMedia(["(max-width: 720px)"]);
    const user = userEvent.setup();
    renderApp(<Shell />);
    serve([mine("a", "Alpha")]);
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Menu" })).toBeEnabled();
    });
    await user.click(screen.getByRole("button", { name: "Menu" }));
    await waitFor(() => {
      expect(screen.getByRole("menuitem", { name: "New layout…" })).not.toHaveAttribute(
        "aria-disabled",
        "true",
      );
    });
    expect(menuItems()).toContain("Alpha");
    await user.click(screen.getByRole("menuitem", { name: "New layout…" }));
    expect(screen.getByRole("dialog", { name: "New layout" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(screen.getByRole("menuitem", { name: "Manage layouts…" }));
    expect(screen.getByRole("dialog", { name: "Layouts" })).toBeInTheDocument();
  });
});

describe("before the backend's layouts have loaded", () => {
  it("nothing can be changed (a save would overwrite what the backend holds)", () => {
    mockLayouts();
    server.use(http.get(`${BASE}/api/layouts`, () => new Promise(() => undefined)));
    renderApp(<Shell />);
    expect(within(nav()).getByRole("button", { name: "New layout" })).toBeDisabled();
    expect(within(nav()).getByRole("button", { name: "Options for Overview" })).toBeDisabled();
  });
});
