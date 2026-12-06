import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { agentsLiveSchema, runDetailSchema } from "@/api/agents";
import { liveBody, openAllFamilies, run } from "@/test/agents";
import { PRIVACY_LEVELS } from "../privacy";
import { privateLeaks, renderWidget } from "../test-utils";
import def from "./index";
import { agentTypeName } from "./naming";

/* Stage 4 hand checks: a subagent row is named by its task description (the titles opt-in) or, without one, by its
 * agent type; never by its parent's project hash again. */

function child(overrides: Parameters<typeof run>[0] = {}) {
  return run({
    run_id: "kid",
    link: "subagent",
    model: "claude-haiku-5-5",
    project: "#a1b2c3",
    ...overrides,
  });
}

/** B6b: the grid's families start closed; every test here looks inside one. */
function show(...args: Parameters<typeof renderWidget>) {
  const harness = renderWidget(...args);
  openAllFamilies();
  return harness;
}

function rowOf(text: string): HTMLElement {
  const row = screen.getByText(text).closest("li");
  expect(row).not.toBeNull();
  return row as HTMLElement;
}

describe("subagent names", () => {
  it.each([
    [{ link: "subagent", agent_type: "Explore" }, "Explore"],
    [{ link: "subagent", agent_type: "general-purpose" }, "general-purpose"],
    [{ link: "subagent", agent_type: "custom" }, "Custom agent"],
    [{ link: "subagent", agent_type: null }, null],
    [{ link: "subagent" }, null],
    [{ link: null, agent_type: "Explore" }, null],
    [{ link: "side_session", agent_type: "Explore" }, null],
  ])("agentTypeName(%o) is %s", (fields, name) => {
    expect(agentTypeName(fields)).toBe(name);
  });

  it("titles off: the agent type is the first line, the link and the project the second", () => {
    show(def, {
      state: "ok",
      data: liveBody([run({ children: [child({ agent_type: "Explore" })] })]),
    });
    const row = rowOf("Explore");
    expect(within(row).getByText(/^subagent · /)).toBeInTheDocument();
    expect(within(row).getByText(/claude-haiku-5-5/)).toBeInTheDocument();
    // the project is on the second line only, never the row's name
    expect(within(row).getByText("Explore").parentElement?.textContent.startsWith("Explore")).toBe(true);
  });

  it("a user-defined agent type reads as a neutral word, never a hash", () => {
    show(def, {
      state: "ok",
      data: liveBody([run({ children: [child({ agent_type: "custom" })] })]),
    });
    expect(rowOf("Custom agent")).toBeInTheDocument();
    expect(screen.queryByText(/h:[0-9a-f]{16}/)).not.toBeInTheDocument();
  });

  it("titles on: the task description wins over the agent type", () => {
    show(def, {
      state: "ok",
      data: liveBody([run({ children: [child({ title: "Find the flaky test", agent_type: "Explore" })] })]),
    });
    const row = rowOf("Find the flaky test");
    expect(within(row).queryByText("Explore")).not.toBeInTheDocument();
  });

  it("an older server that sends no type: the row is named as before (its project)", () => {
    show(def, { state: "ok", data: liveBody([run({ children: [child()] })]) });
    expect(screen.getByText(/^subagent · claude-haiku-5-5$/)).toBeInTheDocument();
  });

  it("a top-level run is never named by an agent type", () => {
    show(def, { state: "ok", data: liveBody([run({ agent_type: "Explore", project: "Orion" })]) });
    expect(screen.queryByText("Explore")).not.toBeInTheDocument();
  });

  it.each(PRIVACY_LEVELS.filter((l) => l !== "off"))(
    "at privacy %s no description is in the DOM",
    (level) => {
      // the server never sends it there; the client masks a title it was sent anyway
      show(
        def,
        {
          state: "ok",
          data: liveBody([run({ children: [child({ title: "Secret-Task-Z", agent_type: "Explore" })] })]),
        },
        level,
      );
      expect(privateLeaks(["Secret-Task-Z"])).toEqual([]);
    },
  );

  it("an agent type shows at semi and is masked at full, even when the server sent it", () => {
    const data = liveBody([run({ children: [child({ agent_type: "Explore" })] })]);
    show(def, { state: "ok", data }, "semi");
    expect(screen.getByText("Explore")).toBeInTheDocument();
  });

  it("at privacy full an agent type sent anyway is not in the DOM", () => {
    show(
      def,
      { state: "ok", data: liveBody([run({ children: [child({ agent_type: "Explore" })] })]) },
      "full",
    );
    expect(privateLeaks(["Explore"])).toEqual([]);
  });

  it("the schemas take a type, null or none, and refuse anything that is not a plain word", () => {
    const body = (agentType: unknown) =>
      liveBody([run({ children: [child({ agent_type: agentType as string })] })]);
    for (const ok of ["Explore", "general-purpose", "image-generator", "custom", null, undefined])
      expect(agentsLiveSchema.safeParse(body(ok)).success).toBe(true);
    for (const bad of ["two words", "x".repeat(41), "<b>", 3])
      expect(agentsLiveSchema.safeParse(body(bad)).success).toBe(false);
    const detail = runDetailSchema.shape.run.shape.agent_type;
    expect(detail.safeParse("Explore").success && !detail.safeParse("a b").success).toBe(true);
  });
});
