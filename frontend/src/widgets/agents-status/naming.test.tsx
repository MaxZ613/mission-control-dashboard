import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import {
  AGENTS_RUN_KEY,
  agentsLiveSchema,
  attentionItemSchema,
  cleanLabel,
  LABEL_RX,
  LAUNCHES_KEY,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import {
  AGENTS_BASE,
  attentionBody,
  attentionItem,
  liveBody,
  openAllFamilies,
  run,
  signedJson,
} from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import attentionDef from "../agents-attention/index";
import { PRIVACY_LEVELS } from "../privacy";
import { privateLeaks, renderWidget } from "../test-utils";
import def from "./index";
import { modelLine, renameProblem, shortModel, useRenameProject } from "./naming";

const HASH = "h:a1b2c3d4e5f60001";

/** Answers the settings route with `answer` (signed) and records each body it was sent. */
function settingsRoute(
  answer: unknown = { ok: true, titles: false, labels: 1, purged: 0 },
  status = 200,
): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      bodies.push(await request.clone().json());
      return signedJson(request, answer, status);
    }),
  );
  return bodies;
}

describe("names: the model line", () => {
  it.each([
    ["gemini-3.1-pro-preview", "3.1 Pro"],
    ["gemini-3.8-flash", "3.8 Flash"],
    ["gemini-3-flash-lite-preview", "3 Flash Lite"],
    ["claude-opus-5-5", "claude-opus-5-5"],
    ["gemini-", "gemini-"],
  ])("shortModel(%s) is %s", (id, short) => {
    expect(shortModel(id)).toBe(short);
  });

  const base = {
    kind: "antigravity",
    model: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
  } as const;
  it("a reported model wins; an Antigravity run without one shows its class and the assumed model", () => {
    expect(modelLine({ ...base, kind: "claude-code", model: "claude-opus-5-5" })).toBe("claude-opus-5-5");
    expect(
      modelLine({
        ...base,
        run_class: "orchestrator",
        assumed_model: "gemini-3.1-pro-preview",
        assumed_basis: "assumed",
      }),
    ).toBe("orchestrator · 3.1 Pro (assumed)");
    expect(
      modelLine({
        ...base,
        model: "other",
        run_class: "subagent",
        assumed_model: "gemini-3.8-flash",
        assumed_basis: "tier",
      }),
    ).toBe("subagent · 3.8 Flash (by tier)");
    expect(modelLine({ ...base, run_class: "solo" })).toBe("solo");
    expect(
      modelLine(
        { ...base, run_class: "subagent", assumed_model: "gemini-3.8-flash", assumed_basis: "tier" },
        { omitClass: true },
      ),
    ).toBe("3.8 Flash (by tier)");
    expect(modelLine(base)).toBe("Antigravity");
    expect(modelLine({ ...base, model: "other" })).toBe("other");
  });

  it("an enterprise-install run says so after its model, or is named by its kind (A3d)", () => {
    const enterprise = { ...base, kind: "claude-code-3p" };
    expect(modelLine({ ...enterprise, model: "claude-opus-5-5" })).toBe("claude-opus-5-5 · enterprise");
    expect(modelLine(enterprise)).toBe("Claude (enterprise)");
  });
});

describe("names: the label rule matches the collector's", () => {
  it.each([
    ["  Orion  ", "Orion"],
    ["v1.2_beta-3", "v1.2_beta-3"],
    ["a".repeat(40), "a".repeat(40)],
  ])("%j is kept as %j", (text, kept) => {
    expect(cleanLabel(text)).toBe(kept);
  });
  it.each(["", "   ", "a".repeat(41), "C:\\x", "a/b", "név", "x\ny", "a:b", "user@host"])(
    "%j is refused",
    (text) => {
      expect(cleanLabel(text)).toBeNull();
    },
  );
  it("is the collector's exact pattern", () => {
    expect(LABEL_RX.source).toBe("^[A-Za-z0-9 _.-]{1,40}$");
  });
});

describe("names: the schemas", () => {
  it("refuse a malformed project hash, an overlong title and an unknown run class", () => {
    const good = liveBody([run({ title: "Fix the parser" })]);
    expect(agentsLiveSchema.safeParse(good).success).toBe(true);
    for (const bad of [
      { project_hash: "h:XYZ" },
      { title: "x".repeat(81) },
      { run_class: "boss" },
      { stale: "no" },
    ]) {
      expect(agentsLiveSchema.safeParse(liveBody([run(bad as never)])).success).toBe(false);
    }
    expect(attentionItemSchema.safeParse(attentionItem({ project_hash: "l:Mine" })).success).toBe(false);
    const noOlder: Record<string, unknown> = { ...good };
    delete noOlder["older"];
    expect(agentsLiveSchema.safeParse(noOlder).success).toBe(false);
  });
});

describe("names: rows", () => {
  it("a row with a title shows it first and the project on the second line", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ title: "Fix the parser", project: "Orion" })]) });
    const row = screen.getByText("Fix the parser").closest("li");
    expect(row).not.toBeNull();
    expect(
      within(row as HTMLElement).getByRole("button", { name: "Rename project Orion" }),
    ).toBeInTheDocument();
    expect(within(row as HTMLElement).getByText(/claude-opus-4-6/)).toBeInTheDocument();
  });

  it.each(PRIVACY_LEVELS.filter((l) => l !== "off"))(
    "at privacy %s no title or name is in the DOM",
    (level) => {
      renderWidget(
        def,
        { state: "ok", data: liveBody([run({ title: "Secret-Title-X", project: "Secret-Proj-Y" })]) },
        level,
      );
      expect(privateLeaks(["Secret-Title-X", "Secret-Proj-Y"])).toEqual([]);
      expect(screen.queryByRole("button", { name: /Rename/ })).not.toBeInTheDocument();
    },
  );

  it("an Antigravity row shows its class and assumed model", () => {
    const gem = run({
      kind: "antigravity",
      model: "other",
      run_class: "orchestrator",
      assumed_model: "gemini-3.1-pro-preview",
      assumed_basis: "assumed",
    });
    renderWidget(def, { state: "ok", data: liveBody([gem]) });
    expect(screen.getByText("orchestrator · 3.1 Pro (assumed)")).toBeInTheDocument();
  });

  it("a subagent child does not say subagent twice", () => {
    const child = run({
      run_id: "kid",
      kind: "antigravity",
      model: "other",
      link: "subagent",
      run_class: "subagent",
      assumed_model: "gemini-3.8-flash",
      assumed_basis: "tier",
    });
    renderWidget(def, { state: "ok", data: liveBody([run({ children: [child] })]) });
    openAllFamilies(); // B6b: the grid's families start closed
    expect(screen.getByText("subagent · 3.8 Flash (by tier)")).toBeInTheDocument();
  });

  it("a project without a hash, or a server-masked one, is never a rename button", () => {
    renderWidget(def, {
      state: "ok",
      data: liveBody([
        run({ run_id: "a", project: "Plain", project_hash: null }),
        run({ run_id: "b", project: null, project_masked: true }),
        run({ run_id: "c", project: "Bad", project_hash: "h:nothex" }),
      ]),
    });
    expect(screen.queryByRole("button", { name: /Rename/ })).not.toBeInTheDocument();
  });
});

describe("useRenameProject (B9a: the B5/B6a follow-up)", () => {
  it("refetches every agents answer after a rename, the open run's detail and the launched runs included", async () => {
    settingsRoute();
    let rename: ReturnType<typeof useRenameProject> | undefined;
    function Probe() {
      rename = useRenameProject();
      return null;
    }
    const { queryClient } = renderWithData(<Probe />);
    const keys = [["agents-live"], [AGENTS_RUN_KEY, "some-run", "off"], [LAUNCHES_KEY, "off"], ["weather"]];
    for (const key of keys) queryClient.setQueryData(key, { seeded: true });
    await act(async () => {
      await rename?.(HASH, "Orion");
    });
    const stale = keys.map((key) => queryClient.getQueryState(key)?.isInvalidated);
    expect(stale).toEqual([true, true, true, false]); // every agents query, and nothing else
  });
});

describe("names: click to rename", () => {
  it("saves a trimmed name for the project's hash, signed, and closes", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run({ project: "#a1b2c3", project_hash: HASH })]) });
    await user.click(screen.getByRole("button", { name: "Rename project #a1b2c3" }));
    const box = await screen.findByRole("form", { name: "Rename project" });
    const input = within(box).getByRole("textbox", { name: "Project name" });
    expect(input).toHaveValue(""); // an unnamed project starts empty, not with its "#" hash
    expect(within(box).queryByRole("button", { name: "Clear" })).not.toBeInTheDocument();
    await user.type(input, "  Orion  {Enter}"); // Enter saves
    await waitFor(() => {
      expect(screen.queryByRole("form", { name: "Rename project" })).not.toBeInTheDocument();
    });
    expect(bodies).toEqual([{ project_hash: HASH, label: "Orion" }]);
  });

  it("refuses a name the collector would refuse, without a request", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run({ project: "Orion", project_hash: HASH })]) });
    await user.click(screen.getByRole("button", { name: "Rename project Orion" }));
    const box = await screen.findByRole("form", { name: "Rename project" });
    const input = within(box).getByRole("textbox", { name: "Project name" });
    expect(input).toHaveValue("Orion");
    await user.clear(input);
    await user.type(input, "C:\\Users\\someone");
    await user.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByRole("alert")).toHaveTextContent("1 to 40 letters");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(bodies).toEqual([]);
  });

  it("clears a name, and Escape closes without a request", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run({ project: "Orion", project_hash: HASH })]) });
    await user.click(screen.getByRole("button", { name: "Rename project Orion" }));
    expect(await screen.findByRole("textbox", { name: "Project name" })).toHaveFocus(); // the box opens in place, focused
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("form", { name: "Rename project" })).not.toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Rename project Orion" })).toHaveFocus(); // focus goes back to the name
    expect(bodies).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Rename project Orion" }));
    await user.click(
      within(await screen.findByRole("form", { name: "Rename project" })).getByRole("button", {
        name: "Clear",
      }),
    );
    await waitFor(() => {
      expect(bodies).toEqual([{ project_hash: HASH, label: null }]);
    });
  });

  it("a refused or unverified answer is a fixed sentence and the box stays open", async () => {
    settingsRoute({ detail: { message: "the name is not allowed", error: "invalid label" } }, 400);
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run({ project: "Orion", project_hash: HASH })]) });
    await user.click(screen.getByRole("button", { name: "Rename project Orion" }));
    const box = await screen.findByRole("form", { name: "Rename project" });
    await user.click(within(box).getByRole("button", { name: "Save" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("That name is not allowed");
  });

  it("Escape from the box's buttons closes it too, without a request", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run({ project: "Orion", project_hash: HASH })]) });
    await user.click(screen.getByRole("button", { name: "Rename project Orion" }));
    const box = await screen.findByRole("form", { name: "Rename project" });
    within(box).getByRole("button", { name: "Cancel" }).focus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("form", { name: "Rename project" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Rename project Orion" })).toHaveFocus();
    expect(bodies).toEqual([]);
  });

  it("renames from the attention list too", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(attentionDef, {
      state: "ok",
      data: attentionBody([attentionItem({ project: "Vega", project_hash: HASH, title: "Waiting run" })]),
    });
    expect(screen.getByText("Waiting run")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Rename project Vega" }));
    const box = await screen.findByRole("form", { name: "Rename project" });
    await user.clear(within(box).getByRole("textbox", { name: "Project name" }));
    await user.type(within(box).getByRole("textbox", { name: "Project name" }), "Vega Two");
    await user.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ project_hash: HASH, label: "Vega Two" }]);
    });
  });

  it.each([
    ["collector down", "not running"],
    ["unverified answer", "could not be verified"],
    ["collector unverified", "could not be verified"],
    ["timeout", "in time"],
    ["settings unreadable", "delete agents-settings.json"],
    ["invalid request", "not understood"],
    ["other", "was not saved"],
  ])("renameProblem(%s)", (code, text) => {
    expect(renameProblem(new ApiError(503, "x", code))).toContain(text);
    expect(renameProblem(new Error("x"))).toBe("The name was not saved.");
  });
});

describe("names: the older idle line", () => {
  const older = [
    run({ run_id: "o1", project: "Old-One", pill: "idle", status: "idle", stale: true }),
    run({ run_id: "o2", project: "Old-Two", pill: "idle", status: "idle", stale: true }),
  ];

  it("is collapsed with the exact count, and opens to the stale runs", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody([run()], {}, older) });
    const toggle = screen.getByRole("button", { name: /2 older idle/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Old-One")).not.toBeInTheDocument();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const list = screen.getByRole("tree", { name: "Older idle agents" });
    expect(within(list).getByText("Old-One")).toBeInTheDocument();
    expect(within(list).getByText("Old-Two")).toBeInTheDocument();
  });

  it("points at its list only while the list is shown, and names a kept stale parent for screen readers", async () => {
    const user = userEvent.setup();
    const parent = run({
      run_id: "p",
      project: "Kept-Parent",
      pill: "idle",
      status: "idle",
      stale: true,
      children: [run({ run_id: "k", project: "Kept-Parent", link: "subagent" })],
    });
    renderWidget(def, { state: "ok", data: liveBody([parent], {}, older) });
    expect(screen.getByText(/older idle, kept for its live child/)).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: /2 older idle/ });
    expect(toggle).not.toHaveAttribute("aria-controls");
    await user.click(toggle);
    const list = screen.getByRole("tree", { name: "Older idle agents" });
    expect(toggle).toHaveAttribute("aria-controls", list.id);
  });

  it("says how many more the server did not list", async () => {
    const user = userEvent.setup();
    const data = liveBody([], {}, older);
    renderWidget(def, { state: "ok", data: { ...data, counts: { ...data.counts, older_idle: 105 } } });
    await user.click(screen.getByRole("button", { name: /105 older idle/ }));
    expect(screen.getByText("and 103 more")).toBeInTheDocument();
  });

  it("is absent with none, and a stale parent kept for its live child is dimmed and not counted", () => {
    const parent = run({
      run_id: "p",
      status: "idle",
      pill: "idle",
      stale: true,
      children: [run({ run_id: "c", link: "subagent" })],
    });
    renderWidget(def, { state: "ok", data: liveBody([parent]) });
    expect(screen.queryByRole("button", { name: /older idle/ })).not.toBeInTheDocument();
    const rows = document.querySelectorAll("li[data-stale]");
    expect(rows).toHaveLength(1);
    const idle = within(screen.getByLabelText("Live agents by status")).getByText("Idle");
    expect(idle.nextElementSibling).toHaveTextContent("0");
  });
});
