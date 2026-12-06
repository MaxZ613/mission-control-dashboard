import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import type { AgentsProjects } from "@/api/agents";
import { ApiError } from "@/api/client";
import { useSettings } from "@/settings";
import { agentsHandlers, AGENTS_BASE, projectItem, projectsBody, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { NowContext } from "@/widgets/clock";
import {
  hideProblem,
  isOld,
  lastActive,
  OLD_AFTER_DAYS,
  projectMeta,
  resetDismissed,
  useDismissed,
} from "./AgentsProjects";
import { SettingsView } from "./SettingsView";
import { mockApi, renderApp, resetStores } from "./test-utils";

const NOW = Date.parse("2026-11-17T12:00:00Z");
const DAY = 86_400_000;
const ago = (ms: number) => new Date(NOW - ms).toISOString();

const NAMED = "h:a1b2c3d4e5f60001";
const CODE = "h:9f8e7d6c5b4a3921";
const SUGGESTED = "h:d4e5f6a7b8c90004";
const OLD = "h:e5f6a7b8c9d00005";
const HIDDEN_1 = "h:0a1b2c3d4e5f0007";
const HIDDEN_2 = "h:1b2c3d4e5f600008";

function projects(): AgentsProjects["projects"] {
  return [
    projectItem({ project_hash: NAMED, label: "Orion", name: "Orion", last_seen: ago(3 * DAY), runs: 12 }),
    projectItem({
      project_hash: SUGGESTED,
      label: null,
      name: "#d4e5f6",
      last_seen: ago(5 * 3600_000),
      runs: 2,
      kinds: ["claude-code", "antigravity"],
      suggestion: "Demo Atlas",
    }),
    projectItem({ project_hash: CODE, label: null, name: "#9f8e7d", last_seen: ago(40 * 60_000), runs: 1 }),
    projectItem({
      project_hash: OLD,
      label: null,
      name: "#e5f6a7",
      last_seen: ago(20 * DAY),
      runs: 4,
      suggestion: "demo-archive",
    }),
    projectItem({
      project_hash: HIDDEN_1,
      label: null,
      name: "#0a1b2c",
      last_seen: ago(2 * DAY),
      hidden: true,
    }),
    projectItem({
      project_hash: HIDDEN_2,
      label: null,
      name: "#1b2c3d",
      last_seen: ago(30 * DAY),
      hidden: true,
    }),
  ];
}

/** A stand-in collector: the projects answer and the settings route share one state, like the real pair. */
function stateful(initial = projects()) {
  let rows = initial;
  const bodies: unknown[] = [];
  server.use(
    // first: the earliest matching handler of one server.use wins over agentsHandlers' fixed projects answer
    http.get(`${AGENTS_BASE}/api/agents/projects`, ({ request }) => signedJson(request, projectsBody(rows))),
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      const change = (await request.clone().json()) as Record<string, unknown>;
      bodies.push(change);
      rows = rows.map((p) => {
        if (p.project_hash !== change["project_hash"]) return p;
        if ("hidden" in change) return { ...p, hidden: change["hidden"] === true };
        const label = (change["label"] as string | null) ?? null;
        return { ...p, label, name: label ?? `#${p.project_hash.slice(2, 8)}`, suggestion: null };
      });
      return signedJson(request, { ok: true, titles: false, labels: 1, hidden: 0, purged: 0 });
    }),
    ...agentsHandlers(),
  );
  return bodies;
}

function renderSettings() {
  return renderApp(
    <NowContext.Provider value={NOW}>
      <SettingsView tab="agents" />
    </NowContext.Provider>,
  );
}

const list = () => screen.findByRole("list", { name: "Projects" });
const rowOf = (container: HTMLElement, name: string) =>
  within(container).getByText(name, { exact: false, selector: "span" }).closest("li") as HTMLElement;

beforeEach(() => {
  resetStores();
  resetDismissed();
  mockApi();
});

describe("A3c projects list: pure helpers", () => {
  it("folds after exactly OLD_AFTER_DAYS (the boundary is recent), and no activity is old", () => {
    expect(OLD_AFTER_DAYS).toBe(14);
    expect(isOld(ago(14 * DAY), NOW)).toBe(false);
    expect(isOld(ago(14 * DAY + 1000), NOW)).toBe(true);
    expect(isOld(ago(0), NOW)).toBe(false);
    expect(isOld(null, NOW)).toBe(true);
    expect(isOld("not a time", NOW)).toBe(true);
  });

  it("says when a project was last active in words", () => {
    expect(lastActive(ago(10_000), NOW)).toBe("just now");
    expect(lastActive(ago(-60_000), NOW)).toBe("just now"); // clock skew
    expect(lastActive(ago(60_000), NOW)).toBe("1 minute ago");
    expect(lastActive(ago(12 * 60_000), NOW)).toBe("12 minutes ago");
    expect(lastActive(ago(3600_000), NOW)).toBe("1 hour ago");
    expect(lastActive(ago(5 * 3600_000), NOW)).toBe("5 hours ago");
    expect(lastActive(ago(DAY + 1), NOW)).toBe("yesterday");
    expect(lastActive(ago(3 * DAY), NOW)).toBe("3 days ago");
    expect(lastActive(null, NOW)).toBe("no activity yet");
  });

  it("the quiet line: last active, runs, agent kinds", () => {
    const [named, suggested] = projects();
    if (named === undefined || suggested === undefined) throw new Error("fixture");
    expect(projectMeta(named, NOW)).toBe("3 days ago · 12 runs · Claude");
    expect(projectMeta(suggested, NOW)).toBe("5 hours ago · 2 runs · Claude, Antigravity");
    expect(projectMeta(projectItem({ runs: 1, kinds: [], last_seen: null }), NOW)).toBe(
      "no activity yet · 1 run",
    );
  });

  it("a failed hide is a fixed sentence", () => {
    expect(hideProblem(new ApiError(400, "x", "too many hidden"))).toMatch(/At most 500/);
    expect(hideProblem(new ApiError(503, "x", "collector down"))).toMatch(/not running/);
    expect(hideProblem(new ApiError(503, "x", "settings unreadable"))).toMatch(/could not be read/);
    expect(hideProblem(new ApiError(502, "x", "collector unverified"))).toMatch(/could not be verified/);
    expect(hideProblem(new ApiError(0, "x", "timeout"))).toMatch(/in time/);
    expect(hideProblem(new ApiError(500, "C:\\Users\\someone\\leak", "weird"))).toBe(
      "The change was not saved.",
    );
    expect(hideProblem(new Error("x"))).toBe("The change was not saved.");
  });
});

describe("A3c projects list: rows", () => {
  it("a named row, a code row and a code row with a suggestion, each with its quiet line", async () => {
    stateful();
    renderSettings();
    const recent = await list();
    expect(within(recent).getAllByRole("listitem")).toHaveLength(3); // the old and hidden ones are folded
    const named = rowOf(recent, "Orion");
    expect(named).toHaveTextContent("3 days ago · 12 runs · Claude");
    expect(within(named).queryByRole("button", { name: /^Use/ })).not.toBeInTheDocument();
    expect(within(named).getByRole("button", { name: "Clear the name Orion" })).toBeInTheDocument();
    const code = rowOf(recent, "#9f8e7d");
    expect(code).toHaveTextContent("40 minutes ago · 1 run");
    expect(within(code).queryByRole("button", { name: /^Clear/ })).not.toBeInTheDocument();
    const suggested = rowOf(recent, "#d4e5f6");
    expect(suggested).toHaveTextContent("Demo Atlas?");
    expect(within(suggested).getByRole("button", { name: "Use the name Demo Atlas" })).toBeInTheDocument();
    expect(
      within(suggested).getByRole("button", { name: "Dismiss the suggestion Demo Atlas" }),
    ).toBeInTheDocument();
    for (const row of [named, code, suggested])
      expect(within(row).getByRole("button", { name: /^Hide/ })).toBeEnabled();
  });

  it("Use saves the suggestion as the name, then focus is on that row's Rename", async () => {
    const bodies = stateful();
    const user = userEvent.setup();
    renderSettings();
    const recent = await list();
    await user.click(within(recent).getByRole("button", { name: "Use the name Demo Atlas" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ project_hash: SUGGESTED, label: "Demo Atlas" }]);
    });
    const rename = await within(recent).findByRole("button", { name: "Rename Demo Atlas" });
    await waitFor(() => {
      expect(rename).toHaveFocus();
    });
    expect(within(recent).queryByText("Demo Atlas?")).not.toBeInTheDocument();
  });

  it("a refused Use is a fixed sentence and focus stays on Use", async () => {
    stateful();
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(request, { detail: { message: "x", error: "collector down" } }, 503),
      ),
    );
    const user = userEvent.setup();
    renderSettings();
    const use = within(await list()).getByRole("button", { name: "Use the name Demo Atlas" });
    await user.click(use);
    expect(await screen.findByRole("alert")).toHaveTextContent("The collector is not running");
    expect(use).toHaveFocus();
  });

  it("dismiss hides the suggestion for this app session only, sends nothing, and focus goes to Rename", async () => {
    const bodies = stateful();
    const user = userEvent.setup();
    const first = renderSettings();
    const recent = await list();
    await user.click(within(recent).getByRole("button", { name: "Dismiss the suggestion Demo Atlas" }));
    expect(within(recent).queryByText("Demo Atlas?")).not.toBeInTheDocument();
    expect(within(recent).getByRole("button", { name: "Rename #d4e5f6" })).toHaveFocus();
    expect(bodies).toEqual([]);
    for (let i = 0; i < window.localStorage.length; i += 1)
      // nothing stored
      expect(window.localStorage.getItem(window.localStorage.key(i) ?? "")).not.toContain("Demo Atlas");
    first.unmount();
    renderSettings(); // Settings opened again in the same app session: still dismissed
    expect(within(await list()).queryByText("Demo Atlas?")).not.toBeInTheDocument();
    expect(useDismissed.getState().dismissed).toEqual({ [SUGGESTED]: "Demo Atlas" });
  });

  it("a different suggestion for a dismissed project shows again", async () => {
    useDismissed.getState().dismiss(SUGGESTED, "Older Name");
    stateful();
    renderSettings();
    expect(within(await list()).getByText("Demo Atlas?")).toBeInTheDocument();
  });

  it("a project with a name never shows a suggestion, even if the answer carried one", async () => {
    stateful([
      projectItem({
        project_hash: NAMED,
        label: "Orion",
        name: "Orion",
        suggestion: "Other",
        last_seen: ago(0),
      }),
    ]);
    renderSettings();
    expect(within(await list()).queryByText("Other?")).not.toBeInTheDocument();
  });
});

describe("A3c projects list: folds", () => {
  it("projects last active more than 14 days ago fold behind Show N older", async () => {
    stateful();
    const user = userEvent.setup();
    renderSettings();
    await list();
    const toggle = screen.getByRole("button", { name: "▸ Show 1 older" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("list", { name: "Older projects" })).not.toBeInTheDocument();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const older = screen.getByRole("list", { name: "Older projects" });
    expect(rowOf(older, "#e5f6a7")).toHaveTextContent("demo-archive?");
    expect(rowOf(older, "#e5f6a7")).toHaveTextContent("20 days ago · 4 runs");
  });

  it("only old projects: a note instead of an empty list", async () => {
    stateful([projectItem({ project_hash: OLD, label: null, name: "#e5f6a7", last_seen: ago(20 * DAY) })]);
    renderSettings();
    expect(await screen.findByText("No project was active in the last 14 days.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "▸ Show 1 older" })).toBeInTheDocument();
  });

  it("Hide moves a row behind Show N hidden; focus goes to the next row's Hide", async () => {
    const bodies = stateful();
    const user = userEvent.setup();
    renderSettings();
    const recent = await list();
    expect(screen.getByRole("button", { name: "▸ Show 2 hidden" })).toBeInTheDocument();
    await user.click(within(recent).getByRole("button", { name: "Hide Orion" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ project_hash: NAMED, hidden: true }]);
    });
    await waitFor(() => {
      expect(within(recent).getByRole("button", { name: "Hide #d4e5f6" })).toHaveFocus();
    });
    expect(within(recent).queryByText("Orion")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "▸ Show 3 hidden" })).toBeInTheDocument();
  });

  it("hiding the last visible row sends focus to the hidden fold", async () => {
    stateful([projectItem({ project_hash: NAMED, label: "Orion", name: "Orion", last_seen: ago(0) })]);
    const user = userEvent.setup();
    renderSettings();
    await user.click(within(await list()).getByRole("button", { name: "Hide Orion" }));
    const toggle = await screen.findByRole("button", { name: "▸ Show 1 hidden" });
    await waitFor(() => {
      expect(toggle).toHaveFocus();
    });
    expect(screen.getByText("Every project is hidden.")).toBeInTheDocument();
  });

  it("Unhide brings a row back; focus goes to the next hidden row, then to the row itself", async () => {
    const bodies = stateful();
    const user = userEvent.setup();
    renderSettings();
    await list();
    await user.click(screen.getByRole("button", { name: "▸ Show 2 hidden" }));
    const hiddenList = screen.getByRole("list", { name: "Hidden projects" });
    expect(within(hiddenList).queryByRole("button", { name: /^Rename/ })).not.toBeInTheDocument();
    await user.click(within(hiddenList).getByRole("button", { name: "Unhide #0a1b2c" }));
    await waitFor(() => {
      expect(within(hiddenList).getByRole("button", { name: "Unhide #1b2c3d" })).toHaveFocus();
    });
    expect(within(await list()).getByText("#0a1b2c")).toBeInTheDocument(); // last active 2 days ago: a recent row
    await user.click(within(hiddenList).getByRole("button", { name: "Unhide #1b2c3d" }));
    await waitFor(() => {
      expect(bodies).toEqual([
        { project_hash: HIDDEN_1, hidden: false },
        { project_hash: HIDDEN_2, hidden: false },
      ]);
    });
    // no hidden row left and the row went to the folded older list: focus lands on the list's heading
    await waitFor(() => {
      expect(screen.getByText("Projects", { selector: "span" })).toHaveFocus();
    });
    expect(screen.queryByRole("button", { name: /Show \d+ hidden/ })).not.toBeInTheDocument();
  });

  it("while one change is in flight every row's actions wait", async () => {
    stateful();
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        await held;
        return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 1, purged: 0 });
      }),
    );
    const user = userEvent.setup();
    renderSettings();
    const rows = await list();
    await user.click(within(rows).getByRole("button", { name: "Hide Orion" }));
    for (const button of within(rows).getAllByRole("button")) expect(button).toBeDisabled();
    release();
    await waitFor(() => {
      expect(within(rows).getAllByRole("button")[0]).toBeEnabled();
    });
  });

  it("a refused hide says why in fixed text and changes nothing", async () => {
    stateful();
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(
          request,
          { detail: { message: "too many hidden projects", error: "too many hidden" } },
          400,
        ),
      ),
    );
    const user = userEvent.setup();
    renderSettings();
    const hide = within(await list()).getByRole("button", { name: "Hide Orion" });
    await user.click(hide);
    expect(await screen.findByRole("alert")).toHaveTextContent("At most 500 projects can be hidden.");
    expect(hide).toHaveFocus();
    expect(screen.getByRole("button", { name: "▸ Show 2 hidden" })).toBeInTheDocument();
  });

  it("a rename from the list returns focus to its Rename button", async () => {
    stateful();
    const user = userEvent.setup();
    renderSettings();
    const recent = await list();
    await user.click(within(recent).getByRole("button", { name: "Rename #9f8e7d" }));
    const box = within(recent).getByRole("form", { name: "Rename project" });
    await user.type(within(box).getByRole("textbox", { name: "Project name" }), "Lyra{Enter}");
    await waitFor(() => {
      expect(within(recent).getByRole("button", { name: "Rename Lyra" })).toHaveFocus();
    });
  });
});

describe("A3c projects list: privacy", () => {
  it.each(["semi", "full"] as const)(
    "at privacy %s: no names, no suggestions, no folds, nothing new",
    async (privacy) => {
      stateful(); // even if an answer carried them
      useSettings.setState({ privacy });
      renderSettings();
      expect(await screen.findByText("Turn privacy off to see and edit project names.")).toBeInTheDocument();
      for (const text of ["Demo Atlas", "demo-archive", "Orion", "#9f8e7d"])
        expect(screen.queryByText(text, { exact: false })).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: /Show \d+ (older|hidden)|^Hide|^Use|^Unhide/ }),
      ).not.toBeInTheDocument();
    },
  );
});
