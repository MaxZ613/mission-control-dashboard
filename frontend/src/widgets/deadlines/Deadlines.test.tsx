import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { DeadlineTask, Deadlines } from "@/api/schemas";
import { PANEL_MATRIX, privateLeaks, renderWidget, TEST_NOW } from "../test-utils";
import { leftText, statusTones } from "./Deadlines";
import def from "./index";
import { startsIn, whenLabel } from "./when";

const body = loadCapture("ok").routes["/api/deadlines"]?.body as unknown as Deadlines;
const NAMES = body.tasks.map((t) => t.name);
const ALIASES = body.tasks.map((t) => t.alias);
const task = (over: Partial<DeadlineTask>): DeadlineTask => ({ ...(body.tasks[0] as DeadlineTask), ...over });
const items = () => within(screen.getByRole("list", { name: "Deadlines" })).getAllByRole("listitem");

describe("deadlines: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(def, { state, data: body, error: state === "unavailable" ? "no file" : undefined }, privacy);
    const panel = screen.getByRole("region", { name: "Deadlines" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      return;
    }

    expect(items()).toHaveLength(body.tasks.length - 1); // the completed task is not listed
    expect(screen.getByText("6 open")).toBeInTheDocument(); // 7 tasks, one completed
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();

    // AUTHORING's confirmed V1 table: names gone from semi on; aliases (the semi-private name) gone at full.
    const leaks = privateLeaks([...NAMES, ...ALIASES]);
    if (privacy === "off") {
      expect(leaks.length).toBeGreaterThan(0); // the real names are shown
      expect(screen.getByText(NAMES[0] as string)).toBeInTheDocument();
    }
    if (privacy === "semi") {
      expect(privateLeaks(NAMES)).toEqual([]);
      for (const alias of ALIASES.filter((a) => a !== "DemoAlias-F"))
        expect(screen.getByText(alias)).toBeInTheDocument(); // F is completed
    }
    if (privacy === "full") {
      expect(leaks).toEqual([]);
      expect(screen.getAllByRole("img", { name: "hidden" }).length).toBeGreaterThanOrEqual(
        body.tasks.length - 1,
      );
    }
  });
});

describe("deadlines: rows", () => {
  it("lists tasks in the backend's order with the V1 states", () => {
    renderWidget(def, { state: "ok", data: body }, "off");
    const rows = items();
    expect(rows.map((row) => NAMES.find((name) => row.textContent.includes(name)))).toEqual(
      NAMES.filter((name) => name !== "Demo Secret Task Foxtrot"), // completed: hidden
    );
    const text = (name: string) => rows.find((row) => row.textContent.includes(name))?.textContent ?? "";
    expect(text("Demo Secret Task Echo")).toContain("overdue · 49m grace");
    expect(text("Demo Secret Task Golf")).toContain("check dates");
    expect(text("Demo Secret Task Alpha")).toContain("starts in 1h 59m"); // 93563.7 s to the deadline, minus its 24 h length
    expect(text("Demo Secret Task Delta")).toContain("1h 29m"); // 5363.7 s
    expect(text("Demo Secret Task Echo")).toContain("DemoAlias-E"); // the alias beside the name at off
  });

  it("gives each row a labelled status dot and a bar from progress, toned by status", () => {
    renderWidget(def, { state: "ok", data: body }, "off");
    const rows = items();
    const dot = (i: number) => within(rows[i] as HTMLElement).getByRole("img");
    expect(dot(0)).toHaveAccessibleName("Urgent"); // Echo: red
    expect(dot(3)).toHaveAccessibleName("Getting close"); // Charlie: yellow
    expect(dot(4)).toHaveAccessibleName("On track"); // Bravo: green
    const bar = within(rows[3] as HTMLElement).getByRole("progressbar", { name: "Time left, task 4" });
    expect(bar).toHaveAttribute("aria-valuenow", "40");
    expect(bar).toHaveAttribute("data-tone", "amber");
    expect(within(rows[0] as HTMLElement).getByRole("progressbar")).toHaveAttribute("data-tone", "red");
    expect(statusTones("completed")).toEqual({ dot: "muted", bar: "accent", label: "Done" });
  });

  it("masks a task without an alias at semi", () => {
    const data: Deadlines = {
      ...body,
      tasks: [task({ alias: "", name: "Plain Secret" })],
    };
    renderWidget(def, { state: "ok", data }, "semi");
    expect(privateLeaks(["Plain Secret"])).toEqual([]);
    expect(screen.getByRole("img", { name: "hidden" })).toBeInTheDocument();
  });

  it("shows the file, empty and skipped-line notes", () => {
    const missing = renderWidget(def, { state: "ok", data: { ...body, tasks: [], file_found: false } });
    expect(screen.getByText("No deadlines.txt found")).toBeInTheDocument();
    missing.unmount();
    const empty = renderWidget(def, { state: "ok", data: { ...body, tasks: [], skipped_lines: 2 } });
    expect(screen.getByText("No deadlines")).toBeInTheDocument();
    expect(screen.getByText("2 lines skipped")).toBeInTheDocument();
    expect(screen.getByText("0 open")).toBeInTheDocument();
    empty.unmount();
    renderWidget(def, { state: "ok", data: { ...body, skipped_lines: 1 } });
    expect(screen.getByText("1 line skipped")).toBeInTheDocument();
    expect(items()).toHaveLength(6);
  });
});

describe("deadlines: countdown rules", () => {
  const received = TEST_NOW;
  it("counts down each second from the response's seconds, per state", () => {
    const active = task({ state: "active", remaining_seconds: 100 });
    expect(leftText(active, received, received).text).toBe("1m");
    expect(leftText(active, received, received + 41_000).text).toBe("59s");
    expect(leftText(active, received, received + 100_000).text).toBe("0s");
    expect(leftText(active, received, received + 500_000).text).toBe("0s"); // past: never negative text

    const grace = task({ state: "grace", grace_remaining_seconds: 3000 });
    expect(leftText(grace, received, received)).toEqual({ text: "overdue · 50m grace", tone: "red" });
    expect(leftText(grace, received, received + 4_000_000).text).toBe("overdue · 0s grace");

    expect(leftText(task({ state: "completed" }), received, received)).toEqual({
      text: "done",
      tone: "normal",
    });
    expect(leftText(task({ state: "invalid_range" }), received, received)).toEqual({
      text: "check dates",
      tone: "muted-red",
    });
  });

  it("pending: starts in = seconds to the deadline minus the task's length", () => {
    const pending = task({
      state: "pending",
      start: "2026-11-14T10:00:00Z",
      deadline: "2026-11-14T12:00:00Z",
      remaining_seconds: 9000, // starts in 9000 - 7200 = 1800 s
    });
    expect(startsIn(pending, 9000)).toBe(1800);
    expect(leftText(pending, received, received).text).toBe("starts in 30m");
    expect(leftText(pending, received, received + 600_000).text).toBe("starts in 20m");
    expect(startsIn({ start: "junk", deadline: "x" }, 5)).toBeNaN();
    expect(leftText(task({ state: "pending", start: "junk" }), received, received).text).toBe("starts in —");
  });
});

describe("deadlines: the 'when' label (local time, injected clock)", () => {
  const at = (y: number, mo: number, d: number, h = 0, mi = 0) => new Date(y, mo - 1, d, h, mi);
  const now = at(2026, 11, 14, 12, 0).getTime(); // a Saturday
  const label = (d: Date) => whenLabel(d.toISOString(), now);

  it("Today, weekday and date forms, with their boundaries", () => {
    expect(label(at(2026, 11, 14, 23, 59))).toBe("Today 23:59");
    expect(label(at(2026, 11, 14, 0, 5))).toBe("Today 00:05"); // earlier today is still today
    expect(label(at(2026, 11, 15, 0, 0))).toBe("Sun 00:00");
    expect(label(at(2026, 11, 20, 12, 0))).toBe("Fri 12:00"); // +6 days
    expect(label(at(2026, 11, 21, 12, 0))).toBe("Nov 21"); // +7 days
    expect(label(at(2026, 11, 13, 23, 0))).toBe("Nov 13"); // yesterday
    expect(label(at(2027, 1, 3, 9, 0))).toBe("Jan 3");
    expect(whenLabel("not a date", now)).toBe("—");
  });
});
