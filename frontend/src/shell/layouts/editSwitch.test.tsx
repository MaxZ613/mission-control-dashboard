import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Json } from "@/api/__fixtures__/load";
import { toWireLayout, useEditStore, useLayoutNotice, useLayoutStore, type Layout } from "@/layout";
import { server } from "@/test/server";
import { Shell } from "../Shell";
import { BASE, mockApi, mockLayouts, renderApp, resetStores, stubMedia, unstubMedia } from "../test-utils";

const WIDE = ["(min-width: 1101px)", "(min-width: 721px)"];
const mine: Layout = {
  id: "mine",
  name: "Mine",
  hint: "Yours",
  version: 2,
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
};

let puts = 0;
beforeEach(() => {
  resetStores();
  mockApi();
  stubMedia(WIDE);
  puts = 0;
  useEditStore.getState().end();
  useLayoutNotice.setState({ error: null });
});
afterEach(() => {
  useEditStore.getState().end();
  unstubMedia();
});

const nav = () => screen.getByRole("navigation", { name: "Main" });
async function open() {
  const user = userEvent.setup();
  renderApp(<Shell />); // (it answers "nothing saved" itself; ours goes in after it)
  mockLayouts({ version: 2, active: null, layouts: [toWireLayout(mine)] } as Json);
  server.use(
    http.put(`${BASE}/api/layouts`, async ({ request }) => {
      puts += 1;
      return HttpResponse.json((await request.json()) as never);
    }),
  );
  await waitFor(() => {
    expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
  });
  await user.click(await screen.findByRole("button", { name: "Edit layout" }));
  await screen.findByRole("button", { name: "Done" });
  return user;
}
const change = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole("button", { name: "Remove Weather" }));
};
const activeName = () => useLayoutStore.getState().activeId;

describe("switching layouts while editing", () => {
  it("with changes: asks 'Discard changes to <layout>?'; Keep editing stays, Discard ends the session and switches", async () => {
    const user = await open();
    await change(user);
    await user.click(within(nav()).getByRole("button", { name: "Focus" }));
    const dialog = await screen.findByRole("dialog", { name: "Discard changes to Overview?" });
    expect(activeName()).toBe("overview");
    await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(useEditStore.getState().editing).toBe(true);
    expect(useEditStore.getState().draft.some((i) => i.id === "weather-1")).toBe(false);
    expect(activeName()).toBe("overview");

    await user.click(within(nav()).getByRole("button", { name: "Focus" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(activeName()).toBe("focus");
    });
    expect(useEditStore.getState().editing).toBe(false);
    expect(await screen.findByRole("heading", { level: 1, name: "Focus" })).toBeInTheDocument();
    // nothing was saved for the discarded edit
    expect(
      useLayoutStore
        .getState()
        .layouts.find((l) => l.id === "overview")
        ?.items.some((i) => i.id === "weather-1"),
    ).toBe(true);
  });

  it("without changes: edit mode ends and the layout switches, with no question", async () => {
    const user = await open();
    await user.click(within(nav()).getByRole("button", { name: "Focus" }));
    await waitFor(() => {
      expect(activeName()).toBe("focus");
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(useEditStore.getState().editing).toBe(false);
  });

  it("clicking the layout that is open changes nothing", async () => {
    const user = await open();
    await change(user);
    await user.click(within(nav()).getByRole("button", { name: "Overview" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(useEditStore.getState().editing).toBe(true);
  });

  it("create, duplicate, delete and the other layout operations are off while editing, and back after Done", async () => {
    const user = await open();
    expect(within(nav()).getByRole("button", { name: "New layout" })).toBeDisabled();
    expect(within(nav()).getByRole("button", { name: "Options for Mine" })).toBeDisabled();
    expect(within(nav()).getByRole("button", { name: "Options for Overview" })).toBeDisabled();
    await change(user);
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(within(nav()).getByRole("button", { name: "New layout" })).toBeEnabled();
    expect(within(nav()).getByRole("button", { name: "Options for Mine" })).toBeEnabled();
  });

  it("Done saves once through the layout queue, and the layouts the sidebar shows are the saved ones", async () => {
    const user = await open();
    await change(user);
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => {
      expect(useEditStore.getState().editing).toBe(false);
    });
    expect(puts).toBe(1);
    expect(
      useLayoutStore
        .getState()
        .layouts.find((l) => l.id === "overview")
        ?.items.some((i) => i.id === "weather-1"),
    ).toBe(false);
  });

  it("opening Settings while editing asks when there are changes, and otherwise just ends edit mode", async () => {
    const user = await open();
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(useEditStore.getState().editing).toBe(false);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.click(within(nav()).getByRole("button", { name: "Overview" }));
    await user.click(await screen.findByRole("button", { name: "Edit layout" }));
    await change(user);
    await user.click(screen.getByRole("button", { name: "Settings" }));
    const dialog = await screen.findByRole("dialog", { name: "Discard changes to Overview?" });
    await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    expect(useEditStore.getState().editing).toBe(true);
  });

  it("ignores a layout click while Done is saving", async () => {
    const user = await open();
    await change(user);
    useEditStore.getState().setSaving(true);
    await user.click(within(nav()).getByRole("button", { name: "Focus" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(activeName()).toBe("overview");
    useEditStore.getState().setSaving(false);
  });
});
