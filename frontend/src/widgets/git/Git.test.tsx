import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { gitSchema, type GitBody, type GitProject } from "@/api/schemas";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { TEST_API_BASE } from "@/test/setup";
import { Panel } from "../Panel";
import { PANEL_MATRIX, fetchedAtAgo, privateLeaks, renderWidget } from "../test-utils";
import { MAX_TITLES, TITLES_MIN_H } from "./Git";
import def from "./index";

/** The demo's real body (two temp repos, a fake gh, the demo agents). */
const demoBody = loadCapture("ok").routes["/api/git"]?.body as unknown as GitBody;
const PRIVATE = [
  "Mission Control (demo)",
  "Website (demo)",
  "feature/demo-widgets",
  "redesign/landing-page",
  "Demo Secret PR Widget Polish",
  "Demo Secret PR Draft Layout",
];

const base: GitProject = {
  id: "h:1111111111110001",
  name: "Alpha Project",
  git: {
    branch: "main",
    detached: false,
    ahead: 0,
    behind: 0,
    staged: 0,
    changed: 0,
    untracked: 0,
    conflicted: 0,
    worktrees: 1,
  },
  error: null,
  prs: [],
  prs_reason: null,
  agents: { running: 0, waiting: 0, idle: 0 },
  agents_reason: null,
};
const project = (
  patch: Partial<GitProject>,
  git: Partial<NonNullable<GitProject["git"]>> = {},
): GitProject => ({
  ...base,
  ...patch,
  git: patch.git === null ? null : { ...(base.git as NonNullable<GitProject["git"]>), ...git },
});
const bodyOf = (...projects: GitProject[]): GitBody => ({
  projects,
  available: projects.length > 0,
  reason: projects.length > 0 ? null : "no launch repos",
  fetched_at: fetchedAtAgo(10),
  stale: false,
  error: null,
});
/** The project rows (the list's own items, not the PR titles nested in them). */
const rows = (): HTMLElement[] =>
  Array.from(screen.getByRole("list", { name: "Projects" }).children) as HTMLElement[];

describe("git widget", () => {
  it("the demo body passes the schema and names every private demo string", () => {
    expect(gitSchema.safeParse(demoBody).success).toBe(true);
    const text = JSON.stringify(demoBody);
    for (const needle of PRIVATE) expect(text).toContain(needle);
  });

  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: demoBody, error: state === "unavailable" ? "demo" : undefined },
      privacy,
    );
    if (state === "loading") expect(screen.getByText("Loading")).toBeInTheDocument();
    else if (state === "unavailable") expect(screen.getByText("Not available yet")).toBeInTheDocument();
    else {
      expect(screen.getByRole("heading", { name: "Git and projects" })).toBeInTheDocument();
      expect(screen.getByText("2 projects")).toBeInTheDocument();
      // counts and PR numbers are never masked
      expect(screen.getByRole("img", { name: "1 ahead, 0 behind" })).toBeInTheDocument();
      expect(screen.getByText("PRs: 2 open · 1 draft")).toBeInTheDocument();
      expect(screen.getByText("#12")).toBeInTheDocument();
      expect(screen.getAllByText("1 changed")).toHaveLength(2);
    }
    if (privacy === "off" && state !== "loading" && state !== "unavailable") {
      expect(privateLeaks(PRIVATE)).toEqual(PRIVATE.map((needle) => `text: ${needle}`)); // all shown, none in an attribute
    } else {
      expect(privateLeaks(PRIVATE)).toEqual([]); // names, branches and PR titles masked from semi up
    }
  });

  it("a row: name, branch, ahead and behind, worktrees, chips, PRs and agents", () => {
    renderWidget(def, { state: "ok", data: demoBody });
    const [first, second] = rows();
    if (first === undefined || second === undefined) throw new Error("two rows expected");
    expect(first).toHaveTextContent("Mission Control (demo)");
    expect(first).toHaveTextContent("feature/demo-widgets");
    expect(first).toHaveTextContent("1 worktree");
    expect(within(first).getByText("1 untracked")).toBeInTheDocument();
    expect(within(first).getByRole("list", { name: "Open pull requests" })).toHaveTextContent(
      "#12 Demo Secret PR Widget Polish#14 Demo Secret PR Draft Layout draft",
    );
    expect(first).toHaveTextContent(/Agents: \d+ running · \d+ waiting on you · \d+ idle/);
    expect(second).toHaveTextContent("no upstream");
    expect(second).toHaveTextContent("PRs: GitHub CLI not available");
    expect(second).toHaveTextContent("Agents: none seen yet");
  });

  it("chips: a calm clean chip, amber counts for changes, and conflicts first", () => {
    renderWidget(def, {
      state: "ok",
      data: bodyOf(
        project({ id: "h:a", name: "Clean one" }),
        project({ id: "h:b", name: "Busy one" }, { staged: 2, changed: 3, untracked: 4, conflicted: 1 }),
      ),
    });
    const [clean, busy] = rows();
    expect(within(clean as HTMLElement).getByText("clean")).toBeInTheDocument();
    expect(within(busy as HTMLElement).queryByText("clean")).toBeNull();
    expect((busy as HTMLElement).textContent).toContain("1 conflict2 staged3 changed4 untracked");
  });

  it("a detached head and a missing upstream are said in plain words; no branch is shown", () => {
    renderWidget(def, {
      state: "ok",
      data: bodyOf(project({}, { detached: true, branch: null, ahead: null, behind: null, worktrees: 3 })),
    });
    expect(screen.getByText("detached HEAD")).toBeInTheDocument();
    expect(screen.getByText("no upstream")).toBeInTheDocument();
    expect(screen.getByText("3 worktrees")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: /ahead/ })).toBeNull();
  });

  it.each([
    ["not a repo", "Not a git repository"],
    ["git missing", "Git is not installed"],
    ["timeout", "Git took too long to answer"],
    ["failed", "Git could not read it"],
    ["unsafe config", "Skipped: its git config would run programs"],
    ["unsafe repo", "Skipped: the folder belongs to another user"],
  ] as const)("a project with the error %s shows the fixed reason, at every privacy level", (error, text) => {
    renderWidget(
      def,
      { state: "ok", data: bodyOf(project({ git: null, error, prs: null, prs_reason: "not checked" })) },
      "full",
    );
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/^PRs/)).toBeNull(); // "not checked": the error line says why
    expect(screen.queryByText("clean")).toBeNull();
  });

  it.each([
    ["gh missing", "PRs: GitHub CLI not available"],
    ["no github remote", "PRs: no GitHub remote"],
    ["gh failed", "PRs: GitHub CLI could not list them"],
  ] as const)("a PR reason %s is a muted line", (reason, text) => {
    renderWidget(def, { state: "ok", data: bodyOf(project({ prs: null, prs_reason: reason })) }, "semi");
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it.each([
    ["agents off", "Agents: off"],
    ["none seen yet", "Agents: none seen yet"],
    ["unavailable", "Agents: unavailable"],
  ] as const)("an agents reason %s is a muted line", (reason, text) => {
    renderWidget(def, { state: "ok", data: bodyOf(project({ agents: null, agents_reason: reason })) });
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("the agents line names only the groups that have someone, and says when nobody works there", () => {
    renderWidget(def, {
      state: "ok",
      data: bodyOf(
        project({ id: "h:a", name: "A", agents: { running: 3, waiting: 1, idle: 0 } }),
        project({ id: "h:b", name: "B", agents: { running: 0, waiting: 0, idle: 0 } }),
      ),
    });
    expect(screen.getByText("Agents: 3 running · 1 waiting on you")).toBeInTheDocument();
    expect(screen.getByText("Agents: none working")).toBeInTheDocument();
  });

  it("PR titles show only when the card is tall enough, at most a few, with the rest counted", () => {
    const prs = Array.from({ length: MAX_TITLES + 2 }, (_, i) => ({
      number: i + 1,
      title: `Title ${String(i + 1)}`,
      draft: false,
    }));
    const data = bodyOf(project({ prs }));
    const { unmount } = renderWidget(def, { state: "ok", data }, "off", { w: 6, h: TITLES_MIN_H });
    expect(screen.getByText("PRs: 5 open")).toBeInTheDocument();
    expect(
      within(screen.getByRole("list", { name: "Open pull requests" })).getAllByRole("listitem"),
    ).toHaveLength(MAX_TITLES + 1);
    expect(screen.getByText("+ 2 more")).toBeInTheDocument();
    unmount();
    renderWidget(def, { state: "ok", data }, "off", { w: 6, h: TITLES_MIN_H - 1 });
    expect(screen.getByText("PRs: 5 open")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Open pull requests" })).toBeNull();
    expect(screen.queryByText("Title 1")).toBeNull();
  });

  it("no PR open says so", () => {
    renderWidget(def, { state: "ok", data: bodyOf(project({ prs: [] })) });
    expect(screen.getByText("PRs: none open")).toBeInTheDocument();
  });

  it("a full list (the backend asks gh for at most 20) says there may be more", () => {
    const prs = (n: number) =>
      Array.from({ length: n }, (_, i) => ({ number: i + 1, title: `T${String(i)}`, draft: false }));
    const { unmount } = renderWidget(def, { state: "ok", data: bodyOf(project({ prs: prs(20) })) });
    expect(screen.getByText("PRs: 20+ open")).toBeInTheDocument();
    unmount();
    renderWidget(def, { state: "ok", data: bodyOf(project({ prs: prs(19) })) });
    expect(screen.getByText("PRs: 19 open")).toBeInTheDocument();
  });

  it("PRs skipped because the fetch ran out of time say so; after a git error the error line speaks", () => {
    const { unmount } = renderWidget(def, {
      state: "ok",
      data: bodyOf(project({ prs: null, prs_reason: "not checked" })),
    });
    expect(screen.getByText("PRs: not checked this time (the repos were slow)")).toBeInTheDocument();
    unmount();
    renderWidget(def, {
      state: "ok",
      data: bodyOf(project({ git: null, error: "timeout", prs: null, prs_reason: "not checked" })),
    });
    expect(screen.getByText("Git took too long to answer")).toBeInTheDocument();
    expect(screen.queryByText(/^PRs:/)).toBeNull();
  });

  it("the schema is strict inside a row too: a path or hash added to git, a PR or the agents fails the parse", () => {
    const ok = bodyOf(project({ prs: [{ number: 1, title: "T", draft: false }] }));
    expect(gitSchema.safeParse(ok).success).toBe(true);
    const row = ok.projects[0] as GitProject;
    const bad = [
      { ...row, git: { ...(row.git as NonNullable<GitProject["git"]>), path: "C:/x" } },
      { ...row, prs: [{ number: 1, title: "T", draft: false, headRefName: "topic" }] },
      { ...row, agents: { running: 0, waiting: 0, idle: 0, hashes: ["h:aaaaaaaaaaaa0001"] } },
    ];
    for (const projectRow of bad)
      expect(gitSchema.safeParse({ ...ok, projects: [projectRow] }).success).toBe(false);
  });

  it.each([
    ["no launch repos", "No projects yet: add a launch repo on the Agents page"],
    ["unapproved", "No approved projects: approve the launch repos with Windows Hello"],
    ["unverified", "Projects not verified yet: the collector is not answering"],
    ["agents off", "No projects: the agents service is off"],
    ["unreadable", "The projects list could not be read"],
    ["something new", "No projects to show"],
  ])("an empty list says why (%s)", (reason, text) => {
    renderWidget(def, { state: "ok", data: { ...bodyOf(), reason } });
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.getByText("no projects")).toBeInTheDocument();
  });

  it("a long list scrolls inside the card body at its default size", () => {
    const many = Array.from({ length: 12 }, (_, i) =>
      project({ id: `h:${String(i)}`, name: `Project ${String(i)}` }),
    );
    renderWidget(def, { state: "ok", data: bodyOf(...many) });
    expect(rows()).toHaveLength(12);
    expect(screen.getByText("12 projects")).toBeInTheDocument();
    const body = screen.getByRole("list", { name: "Projects" }).closest("[data-card-body]");
    expect(body).not.toBeNull(); // the Panel's scrolling body holds the list (grid.spec checks the real scroll)
  });

  it("offers a refresh: it posts to /api/git/refresh and shows the new body", async () => {
    const user = userEvent.setup();
    const posts = vi.fn();
    server.use(
      http.post(`${TEST_API_BASE}/api/git/refresh`, () => {
        posts();
        const fresher = new Date(Date.parse(demoBody.fetched_at) + 60_000).toISOString(); // newer than the streamed one
        return HttpResponse.json({ ...bodyOf(project({ name: "Fresh Project" })), fetched_at: fresher });
      }),
    );
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={def} privacy="off" size={def.defaultSize} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("git", { version: 1, available: true, body: demoBody, error: null });
    });
    expect(screen.getByText("Mission Control (demo)")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh Git and projects" }));
    expect(posts).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.getByText("Fresh Project")).toBeInTheDocument();
    });
  });
});
