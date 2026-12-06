import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { PipelineLog } from "@/api/schemas";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import { LogBody, lineKeys } from "./Log";
import def from "./index";
import { atBottom, maskLetters, tagTone } from "./tags";

const body = loadCapture("ok").routes["/api/pipeline-log?limit=100"]?.body as unknown as PipelineLog;
const WORDS = ["Confidential-Merger-Memo", "Private-Salary-Review", "Secret-Launch-Codename"];
const entry = (message: string, tags = ["DASHBOARD"], time: string | null = "10:00:00") => ({
  raw: time === null ? message : `[${time}] ${tags.map((t) => `[${t}]`).join(" ")} ${message}`,
  time,
  tags: time === null ? [] : tags,
  message,
});
const withEntries = (entries: PipelineLog["entries"], over: Partial<PipelineLog> = {}): PipelineLog => ({
  ...body,
  entries,
  total: entries.length,
  ...over,
});
const lines = () => within(screen.getByRole("log", { name: "Pipeline log" })).getAllByRole("listitem");

describe("log: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(def, { state, data: body, error: state === "unavailable" ? "no file" : undefined }, privacy);
    const panel = screen.getByRole("region", { name: "Pipeline log" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      return;
    }

    expect(lines()).toHaveLength(body.entries.length);
    expect(screen.getByText("30 / 100")).toBeInTheDocument();
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    if (privacy === "off") {
      expect(screen.getAllByText(/Step 3 finished: Confidential-Merger-Memo processed/)).toHaveLength(1);
      expect(screen.getByText("stray line without a timestamp")).toBeInTheDocument();
    } else {
      // V1 masks at semi and at full alike; the prefix stays.
      expect(privateLeaks(WORDS)).toEqual([]);
      expect(screen.queryByText(/stray line/)).not.toBeInTheDocument();
      expect(screen.getByText("[23:34:07]")).toBeInTheDocument();
      expect(screen.getAllByText("[CLAUDE]").length).toBeGreaterThan(0);
      expect(screen.getByText("█████ ████ ███████ █ █████████")).toBeInTheDocument(); // the stray line, letter by letter
    }
  });
});

describe("log: tags", () => {
  it("colours tags from the table, case-insensitively, with muted for the rest", () => {
    const table: Record<string, string> = {
      CLAUDE: "accent",
      DASHBOARD: "accent",
      PIPELINE: "accent2",
      INFO: "accent2",
      WARN: "amber",
      WARNING: "amber",
      ERROR: "red",
      FAIL: "red",
      FAILED: "red",
      OK: "green",
      STREAM: "green",
      SUCCESS: "green",
      GEMINI: "muted",
      V2: "muted",
      constructor: "muted", // not an inherited property
      "": "muted",
    };
    for (const [tag, tone] of Object.entries(table)) expect(tagTone(tag), tag).toBe(tone);
    expect(tagTone("error")).toBe("red");
    expect(tagTone("Warn")).toBe("amber");
  });

  it("renders each tag with its tone, the time muted and the message plain", () => {
    renderWidget(def, { state: "ok", data: withEntries([entry("boom", ["ERROR", "GEMINI"], "01:02:03")]) });
    expect(screen.getByText("[01:02:03]")).toBeInTheDocument();
    expect(screen.getByText("[ERROR]")).toHaveAttribute("data-tone", "red");
    expect(screen.getByText("[GEMINI]")).toHaveAttribute("data-tone", "muted");
    expect(screen.getByText(/boom/)).toBeInTheDocument();
  });
});

describe("log: masking", () => {
  it("replaces every letter and digit, keeping punctuation and spacing", () => {
    expect(maskLetters("Step 7: ab-c, Ünï 42!")).toBe("████ █: ██-█, ███ ██!");
    expect(maskLetters("")).toBe("");
  });

  it("masks the whole of an unprefixed line and the message of a prefixed one, at semi", () => {
    const data = withEntries([entry("Zebra Secret 99", ["OK"]), entry("Loose Secret 7", [], null)]);
    renderWidget(def, { state: "ok", data }, "semi");
    expect(privateLeaks(["Zebra", "Secret", "Loose", "99"])).toEqual([]);
    expect(lines()[0]).toHaveTextContent("[10:00:00] [OK]");
    // One "Messages hidden" note for the whole log, and no per-line image role for assistive tech.
    expect(screen.queryAllByRole("img", { name: "hidden" })).toHaveLength(0);
    expect(screen.getAllByText("Messages hidden")).toHaveLength(1);
    expect(lines()[1]).toHaveTextContent("█████ ██████ █");
  });

  it("has no 'Messages hidden' note when nothing is masked", () => {
    renderWidget(def, { state: "ok", data: withEntries([entry("Plain words")]) }, "off");
    expect(screen.queryByText("Messages hidden")).not.toBeInTheDocument();
  });

  it("renders control characters as literal text", () => {
    const esc = "\u001b[31mred\u001b[0m\tand <b>tags</b>";
    renderWidget(def, { state: "ok", data: withEntries([entry(esc)]) });
    expect(lines()[0]?.textContent).toContain(esc);
    expect(document.querySelector("b")).toBeNull();
  });
});

describe("log: the body's own error text", () => {
  it("is shown at off and masked from semi up (a backend-worded error must not leak)", () => {
    const data = { ...withEntries([]), error: "read failed: Secret-Name" };
    const { unmount } = renderWidget(def, { state: "ok", data }, "off");
    expect(screen.getByText("read failed: Secret-Name")).toBeInTheDocument();
    unmount();
    renderWidget(def, { state: "ok", data }, "semi");
    expect(privateLeaks(["Secret-Name", "read failed"])).toEqual([]);
  });
});

describe("log: empty and error states and the meta", () => {
  it("shows STANDBY for an empty log, not-found for a missing file, and the error text", () => {
    const empty = renderWidget(def, { state: "ok", data: withEntries([]) });
    expect(screen.getByText("[STANDBY] No log events buffered in pipeline.log")).toBeInTheDocument();
    expect(screen.queryByRole("log")).not.toBeInTheDocument();
    expect(screen.getByText("0 / 100")).toBeInTheDocument();
    empty.unmount();
    const missing = renderWidget(def, { state: "ok", data: withEntries([], { file_found: false }) });
    expect(screen.getByText("pipeline.log not found")).toBeInTheDocument();
    missing.unmount();
    const failed = renderWidget(def, {
      state: "ok",
      data: withEntries([], { error: "read failed: PermissionError" }),
    });
    expect(screen.getByText("read failed: PermissionError")).toBeInTheDocument();
    expect(screen.queryByText(/STANDBY/)).not.toBeInTheDocument();
    failed.unmount();
    renderWidget(def, {
      state: "ok",
      data: withEntries([entry("kept")], { error: "read failed: OSError", truncated: true }),
    });
    expect(screen.getByText("read failed: OSError")).toBeInTheDocument();
    expect(lines()).toHaveLength(1);
    expect(screen.getByText("1 / 100 (truncated)")).toBeInTheDocument();
  });
});

describe("log: scroll-stick", () => {
  /** Gives the jsdom box the geometry it lacks: a content height, a view height and a writable scrollTop. */
  function layout(box: HTMLElement, scrollHeight: number) {
    Object.defineProperty(box, "scrollHeight", { configurable: true, get: () => scrollHeight });
    Object.defineProperty(box, "clientHeight", { configurable: true, value: 320 });
    Object.defineProperty(box, "scrollTop", { configurable: true, writable: true, value: 0 });
  }
  const make = (n: number) => withEntries(Array.from({ length: n }, (_, i) => entry(`line ${String(i)}`)));
  const props = (data: PipelineLog) =>
    ({
      source: {
        status: "ok",
        data,
        receivedAt: 0,
        stale: false,
        error: null,
        fetchedAt: null,
        version: null,
      },
      privacy: "off",
      size: { w: 12, h: 3 },
    }) as unknown as Parameters<typeof LogBody>[0];

  it("follows new lines only while the view is at the bottom", () => {
    const view = render(<LogBody {...props(make(10))} />);
    const box = screen.getByRole("log");
    expect(box).toHaveAttribute("tabindex", "0"); // keyboard-scrollable
    layout(box, 1000);
    box.scrollTop = 680; // exactly at the bottom: 1000 - 680 - 320 = 0
    fireEvent.scroll(box);

    view.rerender(<LogBody {...props(make(11))} />);
    expect(box.scrollTop).toBe(1000); // followed

    box.scrollTop = 100; // the reader scrolled up
    fireEvent.scroll(box);
    view.rerender(<LogBody {...props(make(12))} />);
    expect(box.scrollTop).toBe(100); // left alone

    box.scrollTop = 677; // within 4 px of the bottom counts as the bottom
    fireEvent.scroll(box);
    view.rerender(<LogBody {...props(make(13))} />);
    expect(box.scrollTop).toBe(1000);
  });

  it("keeps a stable key per line as the 100-line buffer rolls, and numbers repeats", () => {
    const first = lineKeys(make(100).entries).map((k) => k.key);
    const rolled = lineKeys(make(101).entries.slice(1)).map((k) => k.key);
    expect(rolled.slice(0, 99)).toEqual(first.slice(1)); // the same lines keep their keys
    const twice = lineKeys([entry("same"), entry("same")]).map((k) => k.key);
    expect(new Set(twice).size).toBe(2);
  });

  it("a box that returns after an empty spell opens at the bottom", () => {
    const view = render(<LogBody {...props(make(10))} />);
    const box = screen.getByRole("log");
    layout(box, 1000);
    box.scrollTop = 0;
    fireEvent.scroll(box); // scrolled up: not pinned
    view.rerender(<LogBody {...props(make(0))} />);
    view.rerender(<LogBody {...props(make(10))} />);
    const back = screen.getByRole("log");
    layout(back, 1000);
    view.rerender(<LogBody {...props(make(11))} />);
    expect(back.scrollTop).toBe(1000);
  });

  it("atBottom has a 4 px tolerance", () => {
    expect(atBottom({ scrollHeight: 1000, clientHeight: 320, scrollTop: 676 })).toBe(true);
    expect(atBottom({ scrollHeight: 1000, clientHeight: 320, scrollTop: 675 })).toBe(false);
  });
});
