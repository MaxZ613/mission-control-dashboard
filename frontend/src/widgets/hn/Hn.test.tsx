import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { Hn } from "@/api/schemas";
import { PANEL_MATRIX, renderWidget } from "../test-utils";
import def from "./index";

const body = loadCapture("ok").routes["/api/hn"]?.body as unknown as Hn;
const first = body.stories[0];
if (first === undefined) throw new Error("fixture has no stories");

const withStories = (stories: Hn["stories"]): Hn => ({ ...body, stories });
const story = (patch: Partial<Hn["stories"][number]>) => ({ ...first, ...patch });

let open: Mock;
beforeEach(() => {
  open = vi.fn();
  vi.stubGlobal("open", open);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("hn widget", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(def, { state, data: body, error: state === "unavailable" ? "demo" : undefined }, privacy);
    if (state === "loading") expect(screen.getByText("Loading")).toBeInTheDocument();
    else if (state === "unavailable") expect(screen.getByText("Not available yet")).toBeInTheDocument();
    else {
      expect(screen.getByRole("heading", { name: "Hacker News" })).toBeInTheDocument();
      // HN has nothing private: the same stories at every level.
      expect(screen.getByRole("link", { name: first.title })).toBeInTheDocument();
      expect(screen.getByText("top 5")).toBeInTheDocument();
    }
  });

  it("a row: rank, title link, domain, points, comments, age, and a discuss link", () => {
    renderWidget(def, { state: "ok", data: body });
    const rows = within(screen.getByRole("list", { name: "Top stories" })).getAllByRole("listitem");
    expect(rows).toHaveLength(body.stories.length);
    const row = rows[0];
    if (row === undefined) throw new Error("no row");
    expect(within(row).getByText("1")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: first.title })).toHaveAttribute("href", first.url);
    expect(row).toHaveTextContent(/example\.com · 109 points · 35 comments · 7 h ago · discuss/);
    expect(within(row).getByRole("link", { name: `Discuss: ${first.title}` })).toHaveAttribute(
      "href",
      first.hn_url,
    );
  });

  it("clicking a link opens it through openExternal and does not navigate", async () => {
    renderWidget(def, { state: "ok", data: body });
    await userEvent.click(screen.getByRole("link", { name: first.title }));
    expect(open).toHaveBeenLastCalledWith(first.url, "_blank", "noopener,noreferrer");
    await userEvent.click(screen.getByRole("link", { name: `Discuss: ${first.title}` }));
    expect(open).toHaveBeenLastCalledWith(first.hn_url, "_blank", "noopener,noreferrer");
    expect(open).toHaveBeenCalledTimes(2); // jsdom would log "navigation not implemented" (a failure) if it had navigated
  });

  it("links are reachable by keyboard, in order: title then discuss", async () => {
    renderWidget(def, { state: "ok", data: body });
    await userEvent.tab();
    expect(screen.getByRole("link", { name: first.title })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByRole("link", { name: `Discuss: ${first.title}` })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(open).toHaveBeenCalledWith(first.hn_url, "_blank", "noopener,noreferrer");
  });

  it("the description shows in a tooltip on keyboard focus, and only when there is one", async () => {
    renderWidget(def, {
      state: "ok",
      data: withStories([
        story({}),
        story({ id: 2, rank: 2, title: "No description here", description: "" }),
      ]),
    });
    await userEvent.tab();
    expect((await screen.findAllByText(first.description)).length).toBeGreaterThan(0);
    await userEvent.keyboard("{Escape}");
    await userEvent.tab(); // discuss
    await userEvent.tab(); // second title
    expect(screen.getByRole("link", { name: "No description here" })).toHaveFocus();
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("edge cases: null posted_at has no age, singular counts, fewer than 5 stories, 'top n'", () => {
    renderWidget(def, {
      state: "ok",
      data: withStories([story({ posted_at: null, score: 1, comments: 1 })]),
    });
    const row = screen.getAllByRole("listitem")[0];
    expect(row).toHaveTextContent("example.com · 1 point · 1 comment · discuss");
    expect(row).not.toHaveTextContent(/ago/);
    expect(screen.getByText("top 1")).toBeInTheDocument();
  });

  it("a story whose url is not http(s) is plain text, never a link", () => {
    renderWidget(def, {
      state: "ok",
      data: withStories([story({ url: "javascript:alert(1)", title: "Bad one", hn_url: "file:///x" })]),
    });
    expect(screen.getByText("Bad one")).toBeInTheDocument();
    expect(screen.queryAllByRole("link")).toHaveLength(0);
  });

  it("no stories shows an empty note", () => {
    renderWidget(def, { state: "ok", data: withStories([]) });
    expect(screen.getByText("No stories right now")).toBeInTheDocument();
    expect(screen.getByText("top 0")).toBeInTheDocument();
  });

  it("a very long title and an extreme score render in full", () => {
    renderWidget(def, {
      state: "ok",
      data: withStories([story({ title: "x".repeat(300), score: 1_234_567 })]),
    });
    expect(screen.getByRole("link", { name: "x".repeat(300) })).toBeInTheDocument();
    expect(screen.getByText("1234567 points")).toBeInTheDocument();
  });

  it("a stale source shows the stale pill with the same stories", () => {
    renderWidget(def, { state: "stale", data: body, error: "hn down" });
    expect(screen.getByRole("button", { name: /Stale/ })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(body.stories.length);
  });
});
