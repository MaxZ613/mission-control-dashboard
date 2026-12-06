import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Dashboard } from "@/shell/Dashboard";
import { BASE, mockApi, renderApp, resetStores, stubMedia, unstubMedia } from "@/shell/test-utils";
import { server } from "@/test/server";
import { LAYOUTS_KEY } from "../api";
import { OVERVIEW } from "../presets";
import { toWireLayout, type Layout } from "../schema";
import { useLayoutStore } from "../store";
import { escapeAction, isEditable } from "./EditBar";
import { selectDirty, useEditStore } from "./store";

const WIDE = ["(min-width: 1101px)", "(min-width: 721px)"];
const mine: Layout = {
  id: "mine",
  name: "Mine",
  hint: "My own",
  version: 2,
  items: [
    { id: "system-1", widget: "system", x: 0, y: 0, w: 5, h: 4 },
    { id: "weather-1", widget: "weather", x: 5, y: 0, w: 3, h: 4 },
  ],
};

beforeEach(() => {
  resetStores();
  mockApi();
  stubMedia(WIDE);
  useEditStore.getState().end();
});
afterEach(() => {
  useEditStore.getState().end();
  unstubMedia();
});

const edit = () => userEvent.setup();
const start = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole("button", { name: "Edit layout" }));
  await screen.findByRole("button", { name: "Done" });
};
const draftIds = () => useEditStore.getState().draft.map((i) => i.id);
const renderOverview = () => renderApp(<Dashboard layout={OVERVIEW} />);

describe("the Edit layout button", () => {
  it("is unavailable below the layout's own 12 columns: it says so and does nothing, and E does nothing", async () => {
    stubMedia(["(min-width: 721px)"]);
    const user = edit();
    renderOverview();
    const button = screen.getByRole("button", { name: "Edit layout" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await user.click(button);
    await user.keyboard("e");
    expect(useEditStore.getState().editing).toBe(false);
    expect(button).toHaveAttribute("aria-keyshortcuts", "E"); // the tooltip that says why is checked in the e2e spec
  });

  it("starts editing on a click and on the E key, but not while typing in a field", async () => {
    const user = edit();
    renderOverview();
    expect(screen.getByRole("button", { name: "Edit layout" })).not.toHaveAttribute("aria-disabled");
    await user.keyboard("e");
    expect(useEditStore.getState().editing).toBe(true);
    act(() => {
      useEditStore.getState().end();
    });
    const field = document.createElement("input");
    document.body.append(field);
    field.focus();
    await user.keyboard("e");
    expect(useEditStore.getState().editing).toBe(false);
    field.remove();
    await user.keyboard("{Control>}e{/Control}");
    expect(useEditStore.getState().editing).toBe(false);
    await user.click(screen.getByRole("button", { name: "Edit layout" }));
    expect(useEditStore.getState().editing).toBe(true);
  });

  it("gives the focus back to it when editing ends", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Edit layout" })).toHaveFocus();
  });
});

describe("edit mode", () => {
  it("shows the edit bar instead of the controls, a handle and a remove button on every card, and puts focus on the first handle", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    expect(screen.queryByRole("button", { name: /^Privacy:/ })).toBeNull();
    for (const title of [
      "System",
      "Weather",
      "Markets",
      "Deadlines",
      "Hacker News",
      "Pipeline log",
      "World news",
    ]) {
      expect(screen.getByRole("button", { name: `Move ${title}` })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: `Remove ${title}` })).toBeInTheDocument();
    }
    expect(screen.getByRole("button", { name: "Move System" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "Add widget" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Undo" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Redo" })).toBeDisabled();
  });

  it("makes every card body inert (and the header's refresh button goes), then restores them", async () => {
    const user = edit();
    renderOverview();
    expect(screen.getByRole("button", { name: "Refresh Weather" })).toBeInTheDocument();
    await start(user);
    expect(screen.queryByRole("button", { name: "Refresh Weather" })).toBeNull();
    const bodies = document.querySelectorAll<HTMLElement>("[data-card-body]");
    expect(bodies.length).toBe(8); // the Overview cards (GCP usage went in W0, Git and projects came in wi-c)
    for (const body of bodies) expect(body.inert).toBe(true);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    for (const body of document.querySelectorAll<HTMLElement>("[data-card-body]"))
      expect(body.inert).toBe(false);
    expect(screen.getByRole("button", { name: "Refresh Weather" })).toBeInTheDocument();
  });

  it("an unknown widget gets the same handles", async () => {
    const user = edit();
    const ghost: Layout = { ...mine, items: [{ id: "ghost-1", widget: "ghost", x: 0, y: 0, w: 4, h: 3 }] };
    renderApp(<Dashboard layout={ghost} />);
    useLayoutStore.setState({ layouts: [ghost], activeId: "mine" });
    await user.click(screen.getByRole("button", { name: "Edit layout" }));
    expect(await screen.findByRole("button", { name: "Move ghost" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Remove ghost" }));
    expect(screen.queryByRole("button", { name: "Move ghost" })).toBeNull();
  });

  it("the remove button removes the card, shows 'removed · Undo', and Undo brings it back", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    expect(screen.queryByRole("button", { name: "Move Weather" })).toBeNull();
    expect(screen.getByText("Weather removed")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent(
      "Weather removed. Undo brings it back.",
    );
    const toast = screen.getByText("Weather removed").parentElement as HTMLElement;
    await user.click(within(toast).getByRole("button", { name: "Undo removing Weather" }));
    expect(screen.getByRole("button", { name: "Move Weather" })).toBeInTheDocument();
    expect(screen.queryByText("Weather removed")).toBeNull();
  });

  it("the toast goes away by itself after six seconds", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    expect(screen.getByText("Weather removed")).toBeInTheDocument();
    await waitFor(
      () => {
        expect(screen.queryByText("Weather removed")).toBeNull();
      },
      { timeout: 7000 },
    );
  }, 10_000);

  it("after a removal focus goes to the next card's handle", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove System" }));
    expect(screen.getByRole("button", { name: "Move Weather" })).toHaveFocus();
    // Removing the last card in the list falls back to the one before it.
    await user.click(screen.getByRole("button", { name: "Remove World news" }));
    expect(screen.getByRole("button", { name: "Move Pipeline log" })).toHaveFocus();
  });

  it("Undo and Redo buttons and the Ctrl+Z, Ctrl+Shift+Z and Ctrl+Y keys step through the history", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Remove Markets" }));
    expect(draftIds()).toHaveLength(6); // wi-c: eight Overview cards
    await user.keyboard("{Control>}z{/Control}");
    expect(draftIds()).toHaveLength(7);
    await user.keyboard("{Control>}{Shift>}z{/Shift}{/Control}");
    expect(draftIds()).toHaveLength(6);
    await user.keyboard("{Control>}z{/Control}");
    await user.keyboard("{Control>}y{/Control}");
    expect(draftIds()).toHaveLength(6);
    await user.click(screen.getAllByRole("button", { name: "Undo" }).at(-1) as HTMLElement);
    expect(draftIds()).toHaveLength(7);
    await user.click(screen.getByRole("button", { name: "Redo" }));
    expect(draftIds()).toHaveLength(6);
  });

  it("while narrower than 12 columns the draft is kept and a notice says to widen the window", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    stubMedia(["(min-width: 721px)"]);
    act(() => {
      useEditStore.getState().announce("The window got narrower");
      useEditStore.getState().commit(useEditStore.getState().draft.slice(1)); // any change re-renders the bar
    });
    expect(await screen.findByText(/Widen the window to keep editing/)).toBeInTheDocument();
    expect(useEditStore.getState().editing).toBe(true);
    expect(draftIds()).not.toContain("weather-1");
  });

  it("another layout becoming the active one ends the session", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    act(() => {
      useLayoutStore.getState().setActive("focus");
    });
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
  });
});

describe("the keyboard path", () => {
  it("Enter picks a card up, arrows move it, Shift+arrows resize it, Enter drops it: all announced, one history step", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    const announcer = screen.getByRole("status", { name: "Layout editing" });
    const handle = screen.getByRole("button", { name: "Move Weather" });
    handle.focus();
    await user.keyboard("{Enter}");
    expect(handle).toHaveAttribute("aria-pressed", "true");
    expect(announcer).toHaveTextContent("Weather picked up. Column 6, row 1, 3 wide, 4 tall");
    await user.keyboard("{ArrowDown}");
    expect(announcer).toHaveTextContent(/Weather moved\. Column 6, row \d+/);
    await user.keyboard("{Shift>}{ArrowRight}{/Shift}");
    expect(announcer).toHaveTextContent(/Weather resized\. .*4 wide/);
    expect(useEditStore.getState().past).toHaveLength(0);
    await user.keyboard("{ArrowLeft}{ArrowUp}");
    await user.keyboard(" ");
    expect(announcer).toHaveTextContent(/Weather dropped\./);
    expect(handle).toHaveAttribute("aria-pressed", "false");
    expect(useEditStore.getState().past).toHaveLength(1);
    expect(selectDirty(useEditStore.getState())).toBe(true);
  });

  it("Escape puts the picked-up card back and stays in edit mode; a second Escape leaves (a clean draft: at once)", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    const handle = screen.getByRole("button", { name: "Move Weather" });
    handle.focus();
    await user.keyboard("{Enter}{ArrowRight}");
    await user.keyboard("{Escape}");
    expect(useEditStore.getState().editing).toBe(true);
    expect(useEditStore.getState().carry).toBeNull();
    expect(selectDirty(useEditStore.getState())).toBe(false);
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent("Cancelled");
    await user.keyboard("{Escape}");
    expect(useEditStore.getState().editing).toBe(false);
  });

  it("Delete on a handle removes the card, picked up or not; keys with Ctrl, Alt or Meta are left alone", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    const handle = screen.getByRole("button", { name: "Move Weather" });
    handle.focus();
    await user.keyboard("{Control>}{Enter}{/Control}");
    expect(useEditStore.getState().carry).toBeNull();
    await user.keyboard("{Enter}{ArrowRight}{Delete}");
    expect(useEditStore.getState().carry).toBeNull();
    expect(draftIds()).not.toContain("weather-1");
    useEditStore.getState().undo();
    expect(draftIds()).toContain("weather-1");
    expect(useEditStore.getState().draft.find((i) => i.id === "weather-1")).toMatchObject({ x: 5, y: 0 });
  });

  it("other keys do nothing, picked up or not; Tab away puts the card down where it is", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    const handle = screen.getByRole("button", { name: "Move Weather" });
    handle.focus();
    await user.keyboard("a{ArrowDown}");
    expect(useEditStore.getState().carry).toBeNull();
    await user.keyboard("{Enter}a{ArrowRight}");
    await user.keyboard("{Tab}");
    expect(useEditStore.getState().carry).toBeNull();
    expect(useEditStore.getState().past).toHaveLength(1);
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent("Weather dropped");
  });
});

describe("Cancel", () => {
  it("asks before throwing changes away: Keep editing keeps them, Discard changes leaves and restores", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    const dialog = await screen.findByRole("dialog", { name: "Discard your changes?" });
    await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    expect(useEditStore.getState().editing).toBe(true);
    expect(draftIds()).not.toContain("weather-1");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard changes" }),
    );
    expect(useEditStore.getState().editing).toBe(false);
    expect(screen.getByRole("button", { name: "Edit layout" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Weather" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent("Changes discarded");
  });

  it("with nothing changed it leaves at once", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(useEditStore.getState().editing).toBe(false);
  });
});

describe("Escape: the most specific thing first", () => {
  it("a picked-up card is put back before anything else", () => {
    expect(escapeAction({ carrying: true, dialogOpen: true, handled: true })).toBe("put-back");
    expect(escapeAction({ carrying: true, dialogOpen: false, handled: false })).toBe("put-back");
  });
  it("an open dialog (or a key someone already handled) keeps it for itself", () => {
    expect(escapeAction({ carrying: false, dialogOpen: true, handled: false })).toBe("none");
    expect(escapeAction({ carrying: false, dialogOpen: false, handled: true })).toBe("none");
  });
  it("otherwise it asks to leave edit mode", () => {
    expect(escapeAction({ carrying: false, dialogOpen: false, handled: false })).toBe("cancel");
  });

  it("with a dialog open, Escape closes the dialog and edit mode stays; the next Escape asks to leave", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.keyboard("{Escape}");
    await screen.findByRole("dialog", { name: "Discard your changes?" });
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(useEditStore.getState().editing).toBe(true);
    await user.keyboard("{Escape}");
    expect(await screen.findByRole("dialog", { name: "Discard your changes?" })).toBeInTheDocument();
  });

  it("isEditable is true in fields and false elsewhere", () => {
    expect(isEditable(document.createElement("input"))).toBe(true);
    expect(isEditable(document.createElement("textarea"))).toBe(true);
    expect(isEditable(document.createElement("select"))).toBe(true);
    expect(isEditable(document.createElement("button"))).toBe(false);
    expect(isEditable(null)).toBe(false);
  });
});

describe("Done", () => {
  it("with nothing changed it leaves without saving", async () => {
    let puts = 0;
    server.use(
      http.put(`${BASE}/api/layouts`, () => {
        puts += 1;
        return HttpResponse.json({ version: 2, active: null, layouts: [] });
      }),
    );
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(useEditStore.getState().editing).toBe(false);
    expect(puts).toBe(0);
  });

  it("saves the draft with a PUT, leaves edit mode, and the layout shows the saved cards", async () => {
    const sent: { body: { layouts: { id: string; items: unknown[] }[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(sent.body?.layouts).toHaveLength(1);
    expect(sent.body?.layouts[0]?.items).toHaveLength(7); // wi-c: eight Overview cards less Weather
    const saved = useLayoutStore.getState().layouts.find((l) => l.id === "overview");
    expect(saved?.items).toHaveLength(7);
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent("Layout saved");
  });

  it("a failed save keeps the draft, stays in edit mode and says why; trying again works", async () => {
    let refuse = true;
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) =>
        refuse
          ? HttpResponse.json({ detail: { message: "invalid layouts", error: "x" } }, { status: 422 })
          : HttpResponse.json(await request.json()),
      ),
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json({ version: 2, active: null, layouts: [] })),
    );
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /The backend refused your layouts.*Your changes are still here/,
    );
    expect(useEditStore.getState()).toMatchObject({ editing: true, saving: false });
    expect(draftIds()).not.toContain("weather-1");
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "overview")).toEqual(OVERVIEW);
    refuse = false;
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
  });

  it("while it saves, the buttons are off and the grid takes no changes", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        await gate;
        return HttpResponse.json(await request.json());
      }),
    );
    const user = edit();
    renderOverview();
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    screen.getByRole("button", { name: "Move Markets" }).focus();
    await user.keyboard("{Enter}");
    expect(useEditStore.getState().carry).toBeNull();
    await user.keyboard("{Escape}"); // no cancel while saving
    expect(useEditStore.getState().editing).toBe(true);
    release();
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
  });

  it("never saves over a document it could not read: with the load failing, nothing is sent and the draft stays", async () => {
    let puts = 0;
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        puts += 1;
        return HttpResponse.json(await request.json());
      }),
    );
    const user = edit();
    renderOverview();
    server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.error())); // after renderApp's own default
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/nothing was saved/);
    expect(puts).toBe(0);
    expect(useEditStore.getState()).toMatchObject({ editing: true, saving: false });
  });

  it("refuses to save a layout the backend would refuse (an overlap), and says so", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    act(() => {
      useEditStore
        .getState()
        .commit(useEditStore.getState().draft.map((i) => (i.id === "weather-1" ? { ...i, x: 0, y: 0 } : i)));
    });
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/can't be saved/);
    expect(useEditStore.getState().editing).toBe(true);
  });

  it("warns before replacing saved layouts that could not be read, and saves only after a yes", async () => {
    let puts = 0;
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        puts += 1;
        return HttpResponse.json(await request.json());
      }),
    );
    const user = edit();
    const view = renderOverview();
    view.data.queryClient.setQueryData(LAYOUTS_KEY, {
      version: 2,
      active: null,
      layouts: [{ id: "overview", name: 5 }],
    });
    await start(user);
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    const dialog = await screen.findByRole("dialog", { name: "Replace the saved copy that can't be read?" });
    expect(puts).toBe(0);
    await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    expect(puts).toBe(0);
    await user.click(screen.getByRole("button", { name: "Done" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Save anyway" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(puts).toBe(1);
  });
});

describe("Reset to default", () => {
  it("is there for a preset only: disabled while the layout is as shipped, undoable, and saving it removes the override", async () => {
    const sent: { body: { layouts: unknown[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const user = edit();
    renderOverview();
    await start(user);
    const reset = screen.getByRole("button", { name: "Reset to default" });
    expect(reset).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Remove Weather" }));
    expect(reset).toBeEnabled();
    await user.click(reset);
    expect(draftIds()).toContain("weather-1");
    expect(reset).toBeDisabled();
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent(
      "Reset to the default layout",
    );
    await user.keyboard("{Control>}z{/Control}"); // Reset is one undoable step
    expect(draftIds()).not.toContain("weather-1");
    await user.keyboard("{Control>}{Shift>}z{/Shift}{/Control}");
    expect(draftIds()).toContain("weather-1");
    // The layout was saved with a card removed earlier in this test? No: the baseline is the shipped layout, so nothing changed.
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(useEditStore.getState().editing).toBe(false);
    expect(sent.body).toBeNull();
  });

  it("saving a preset that was overridden and then reset sends no override", async () => {
    const overridden: Layout = { ...OVERVIEW, items: OVERVIEW.items.filter((i) => i.id !== "weather-1") };
    useLayoutStore.setState({ layouts: [overridden], activeId: "overview" });
    const sent: { body: { layouts: unknown[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const user = edit();
    renderApp(<Dashboard layout={overridden} />);
    await start(user);
    await user.click(screen.getByRole("button", { name: "Reset to default" }));
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(sent.body).toEqual({ version: 2, active: "overview", layouts: [] });
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "overview")).toEqual(OVERVIEW);
  });

  it("a layout of your own has no Reset button", async () => {
    useLayoutStore.setState({ layouts: [mine], activeId: "mine" });
    const user = edit();
    renderApp(<Dashboard layout={mine} />);
    await start(user);
    expect(screen.queryByRole("button", { name: "Reset to default" })).toBeNull();
    // A saved copy of it is written as it is.
    expect(toWireLayout(mine).id).toBe("mine");
  });
});

describe("Add widget", () => {
  it("adds a card in the first free spot, focuses its handle, announces it, and one Undo takes it away", async () => {
    const user = edit();
    renderOverview();
    await start(user);
    const before = draftIds();
    await user.click(screen.getByRole("button", { name: "Add widget" }));
    const dialog = await screen.findByRole("dialog", { name: "Add a widget" });
    expect(within(dialog).getByRole("button", { name: /Markets/ })).toHaveTextContent("On this layout");
    await user.click(within(dialog).getByRole("button", { name: /Markets/ }));
    await waitFor(() => {
      expect(draftIds()).toHaveLength(before.length + 1);
    });
    const added = useEditStore.getState().draft.find((i) => !before.includes(i.id));
    expect(added).toMatchObject({ widget: "markets" });
    expect(new Set(draftIds()).size).toBe(draftIds().length);
    await waitFor(() => {
      expect(document.activeElement).toHaveAttribute("data-handle-for", added?.id);
    });
    expect(screen.getByRole("status", { name: "Layout editing" })).toHaveTextContent(
      `Markets added at column ${String((added?.x ?? 0) + 1)}, row ${String((added?.y ?? 0) + 1)}`,
    );
    expect(selectDirty(useEditStore.getState())).toBe(true);
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(draftIds()).toEqual(expect.arrayContaining(before));
    expect(draftIds()).toHaveLength(before.length);
    expect(selectDirty(useEditStore.getState())).toBe(false);
  });

  it("Done after an add saves the new card, and a reload-shaped store has it twice (no overlap)", async () => {
    const sent: { body: { layouts: { items: { widget: string }[] }[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const user = edit();
    const view = renderOverview();
    view.data.queryClient.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
    await start(user);
    await user.click(screen.getByRole("button", { name: "Add widget" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /Markets/ }));
    await waitFor(() => {
      expect(draftIds()).toHaveLength(OVERVIEW.items.length + 1);
    });
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(sent.body?.layouts[0]?.items.filter((i) => i.widget === "markets")).toHaveLength(2);
  });
});
