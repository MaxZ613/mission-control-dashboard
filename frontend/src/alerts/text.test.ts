import { describe, expect, it } from "vitest";
import type { AlertKind } from "@/api/agents";
import { alertText, groupText, toastName } from "./text";

// Built from pieces so this file holds no whole key-shaped string (the public copy's scan).
const PLANTED_KEY = ["sk", "ant-api03-PLANTED+SECRET/0000=="].join("-");

describe("toast text: fixed, the project at privacy off at most", () => {
  it("at privacy off: '<project> needs approval / needs input / failed'", () => {
    expect(alertText("approval", "Orion", "off")).toBe("Orion needs approval");
    expect(alertText("input", "#a1b2c3", "off")).toBe("#a1b2c3 needs input");
    expect(alertText("failed", "Vega_2.x-beta", "off")).toBe("Vega_2.x-beta failed");
  });

  it("at semi and full: 'An agent ...' with no name, whatever the alert carries", () => {
    for (const level of ["semi", "full"] as const) {
      expect(alertText("approval", "Orion", level)).toBe("An agent needs approval");
      expect(alertText("input", "Orion", level)).toBe("An agent needs input");
      expect(alertText("failed", "Orion", level)).toBe("An agent failed");
    }
    expect(alertText("approval", null, "off")).toBe("An agent needs approval");
  });

  it("a planted title, tool name, command, path or secret in the project never reaches the text", () => {
    const planted = [
      "Refactor billing for ACME: rm -rf /",
      "Bash(rm -rf ~)",
      "C:\\Users\\someone\\secret.txt",
      PLANTED_KEY,
      "victim@example.com",
      "a".repeat(41),
      "#A1B2C3",
      "Orion\nneeds",
      "",
      "   ",
    ];
    for (const project of planted) {
      expect(toastName(project, "off")).toBeNull();
      expect(alertText("approval", project, "off")).toBe("An agent needs approval");
    }
  });

  it("groups and the summary are a count, never a name", () => {
    const many = (n: number, kind: AlertKind) => Array.from({ length: n }, () => kind);
    expect(groupText(["approval"])).toBe("An agent needs you");
    expect(groupText(["approval", "input", "stuck"])).toBe("3 agents need you");
    expect(groupText(many(50, "failed"))).toBe("50 agents need you");
  });

  it("finished runs are counted apart, never as needing you (B4 defaults)", () => {
    expect(groupText(["finished"])).toBe("An agent finished");
    expect(groupText(["finished", "finished"])).toBe("2 agents finished");
    expect(groupText(["approval", "finished"])).toBe("An agent needs you, 1 finished");
    expect(groupText(["approval", "stuck", "input", "finished", "finished"])).toBe(
      "3 agents need you, 2 finished",
    );
  });
});

describe("B4: finished and stuck", () => {
  it("say the same fixed words, the project at privacy off only", () => {
    expect(alertText("finished", "Orion", "off")).toBe("Orion finished");
    expect(alertText("stuck", "Orion", "off")).toBe("Orion may be stuck");
    for (const level of ["semi", "full"] as const) {
      expect(alertText("finished", "Orion", level)).toBe("An agent finished");
      expect(alertText("stuck", "Orion", level)).toBe("An agent may be stuck");
    }
    expect(alertText("stuck", PLANTED_KEY, "off")).toBe("An agent may be stuck");
  });
});
