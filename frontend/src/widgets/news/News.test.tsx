import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { News } from "@/api/schemas";
import { useSettings } from "@/settings";
import { stubMedia, unstubMedia } from "@/shell/test-utils";
import { PANEL_MATRIX, renderWidget } from "../test-utils";
import def from "./index";
import {
  loopFraction,
  marqueeDuration,
  MARQUEE_PX_PER_SECOND,
  scrollOffsetFromTransform,
  sourceLabel,
} from "./News";

const body = loadCapture("ok").routes["/api/news"]?.body as unknown as News;
const first = body.headlines[0];
if (first === undefined) throw new Error("fixture has no headlines");
const N = body.headlines.length;
const REDUCED = "(prefers-reduced-motion: reduce)";

const withHeadlines = (headlines: News["headlines"]): News => ({ ...body, headlines });
const copy = () => screen.getByTestId("marquee-copy");

let open: Mock;
beforeEach(() => {
  open = vi.fn();
  vi.stubGlobal("open", open);
  act(() => {
    useSettings.setState({ animateNumbers: true });
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  unstubMedia();
  vi.restoreAllMocks();
});

describe("news pure helpers", () => {
  it("marqueeDuration is width / 60 px/s with a floor, and handles 0", () => {
    expect(MARQUEE_PX_PER_SECOND).toBe(60);
    expect(marqueeDuration(6000)).toBe(100);
    expect(marqueeDuration(720)).toBe(12); // exactly the floor
    expect(marqueeDuration(100)).toBe(12);
    expect(marqueeDuration(0)).toBe(12);
  });
  it("sourceLabel turns BBC_WORLD into BBC WORLD", () => {
    expect(sourceLabel("BBC_WORLD")).toBe("BBC WORLD");
    expect(sourceLabel("X")).toBe("X");
  });
});

describe("news resume maths", () => {
  it("scrollOffsetFromTransform reads tx from a matrix and is 0 for none/garbage/positive", () => {
    expect(scrollOffsetFromTransform("matrix(1, 0, 0, 1, -312.5, 0)")).toBe(312.5);
    expect(scrollOffsetFromTransform("matrix(1,0,0,1,0,0)")).toBe(0);
    expect(scrollOffsetFromTransform("none")).toBe(0);
    expect(scrollOffsetFromTransform("")).toBe(0);
    expect(scrollOffsetFromTransform("matrix(1,0,0,1,40,0)")).toBe(0);
    expect(scrollOffsetFromTransform("matrix(1,0,0,1,x,0)")).toBe(0);
  });
  it("loopFraction wraps into [0, 1) and tolerates an unmeasured copy", () => {
    expect(loopFraction(250, 1000)).toBe(0.25);
    expect(loopFraction(1250, 1000)).toBe(0.25);
    expect(loopFraction(2000, 1000)).toBe(0);
    expect(loopFraction(-250, 1000)).toBe(0.75);
    expect(loopFraction(500, 0)).toBe(0);
    expect(loopFraction(Number.NaN, 1000)).toBe(0);
  });
});

describe("news widget", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(def, { state, data: body, error: state === "unavailable" ? "demo" : undefined }, privacy);
    if (state === "loading") expect(screen.getByText("Loading")).toBeInTheDocument();
    else if (state === "unavailable") expect(screen.getByText("Not available yet")).toBeInTheDocument();
    else {
      expect(screen.getByRole("heading", { name: "World news" })).toBeInTheDocument();
      expect(screen.getByText("BBC WORLD")).toBeInTheDocument();
      expect(screen.getByText("58 s ago")).toBeInTheDocument();
    }
  });

  it("animated: headlines are duplicated once; the copy is aria-hidden, inert and read by no one", () => {
    renderWidget(def, { state: "ok", data: body });
    expect(copy()).toHaveAttribute("aria-hidden", "true");
    expect(copy()).toHaveAttribute("inert");
    // each headline is exposed once: one link per headline, none from the copy
    expect(screen.getAllByRole("link")).toHaveLength(N);
    expect(copy().querySelectorAll("a")).toHaveLength(N);
    for (const link of copy().querySelectorAll("a")) expect(link).toHaveAttribute("tabindex", "-1");
    expect(screen.getAllByText(first.title)).toHaveLength(2); // the live one and the hidden copy
  });

  it("the marquee's duration follows the content width (about 60 px/s)", () => {
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(6000);
    renderWidget(def, { state: "ok", data: body });
    expect(copy().parentElement?.style.getPropertyValue("--marquee-duration")).toBe("100s");
  });

  it("reduced motion: no animation track, no copy, a keyboard-scrollable static row", () => {
    stubMedia([REDUCED]);
    renderWidget(def, { state: "ok", data: body });
    expect(screen.queryByTestId("marquee-copy")).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Headlines" })).toHaveAttribute("tabindex", "0");
    expect(screen.getAllByRole("link")).toHaveLength(N);
    expect(screen.getAllByText(first.title)).toHaveLength(1);
  });

  it("'Animations' off behaves like reduced motion", () => {
    act(() => {
      useSettings.setState({ animateNumbers: false });
    });
    renderWidget(def, { state: "ok", data: body });
    expect(screen.queryByTestId("marquee-copy")).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Headlines" })).toHaveAttribute("tabindex", "0");
  });

  it("a headline link opens through openExternal without navigating; the keyboard reaches it", async () => {
    renderWidget(def, { state: "ok", data: body });
    await userEvent.tab();
    const link = screen.getByRole("link", { name: first.title });
    expect(link).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(open).toHaveBeenCalledExactlyOnceWith(first.link, "_blank", "noopener,noreferrer");
    await userEvent.click(link);
    expect(open).toHaveBeenCalledTimes(2);
  });

  it("the age shows in a tooltip on focus", async () => {
    renderWidget(def, { state: "ok", data: body });
    await userEvent.tab();
    // published 04:29:33Z, now 12:00Z
    expect((await screen.findAllByText("7 h ago")).length).toBeGreaterThan(0);
  });

  it("a headline with no link or a non-http(s) link is plain text; null published_at has no tooltip", async () => {
    renderWidget(def, {
      state: "ok",
      data: withHeadlines([
        { title: "No link", link: null, published_at: null },
        { title: "Bad link", link: "javascript:alert(1)", published_at: null },
        { title: "Undated", link: "https://example.com/u", published_at: null },
      ]),
    });
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getAllByText("No link").length).toBeGreaterThan(0);
    await userEvent.tab();
    expect(screen.getByRole("link", { name: "Undated" })).toHaveFocus();
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("no headlines shows a note and no marquee", () => {
    renderWidget(def, { state: "ok", data: withHeadlines([]) });
    expect(screen.getByText("No headlines right now")).toBeInTheDocument();
    expect(screen.queryByTestId("marquee-copy")).not.toBeInTheDocument();
  });

  it("markup in a title renders as text, not as elements", () => {
    const title = `<img src=x onerror=alert(1)> ${"long ".repeat(80)}`.trim();
    renderWidget(def, {
      state: "ok",
      data: withHeadlines([{ title, link: "https://example.com", published_at: null }]),
    });
    expect(screen.getByRole("link", { name: title })).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });
});

describe("news pause and focus", () => {
  it("the Pause button toggles to Play and back (aria-pressed), and exists only when animated", async () => {
    renderWidget(def, { state: "ok", data: body });
    const button = screen.getByRole("button", { name: "Pause" });
    expect(button).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(button);
    expect(screen.getByRole("button", { name: "Play" })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(screen.getByRole("button", { name: "Play" }));
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
  });

  it("static mode has no Pause button", () => {
    stubMedia([REDUCED]);
    renderWidget(def, { state: "ok", data: body });
    expect(screen.queryByRole("button", { name: /Pause|Play/ })).not.toBeInTheDocument();
  });

  it("leaving the ticker resets its scroll position", async () => {
    renderWidget(def, { state: "ok", data: body });
    const group = screen.getByRole("group", { name: "Headlines" });
    await userEvent.tab();
    group.scrollLeft = 500;
    await userEvent.tab({ shift: true }); // out of the group (to the chip or body start)
    await userEvent.tab(); // back in
    await userEvent.tab({ shift: true });
    await userEvent.click(document.body);
    expect(group.scrollLeft).toBe(0);
  });
});

describe("news pause in place and resume from there", () => {
  const DURATION = marqueeDuration(1000); // the copy is faked 1000 px wide
  const trackOf = () => copy().parentElement as HTMLElement;
  const marquee = () => screen.getByRole("group", { name: "Headlines" });

  /** jsdom keeps no scroll offset: give the marquee a plain, observable scrollLeft. */
  function plainScroll(element: HTMLElement) {
    let value = 0;
    Object.defineProperty(element, "scrollLeft", {
      configurable: true,
      get: () => value,
      set: (next: number) => {
        value = next;
      },
    });
  }
  function setup(translateX: number) {
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(1000);
    const real = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((element, pseudo) => {
      const style = real(element, pseudo);
      return element === trackOf()
        ? ({ transform: `matrix(1, 0, 0, 1, ${String(translateX)}, 0)` } as CSSStyleDeclaration)
        : style;
    });
    renderWidget(def, { state: "ok", data: body });
    plainScroll(marquee());
  }
  const delay = () => trackOf().style.animationDelay;

  it("Pause holds the headlines where they are: scrollLeft takes the track's translateX", async () => {
    setup(-300);
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(marquee().scrollLeft).toBe(300);
    expect(screen.getByRole("button", { name: "Play" })).toHaveAttribute("aria-pressed", "true");
  });

  it("Play restarts from the scrolled position (a negative delay), by hand scrolling included", async () => {
    setup(-300);
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    marquee().scrollLeft = 500; // the user scrolled on while paused
    await userEvent.click(screen.getByRole("button", { name: "Play" }));
    expect(parseFloat(delay())).toBeCloseTo(-0.5 * DURATION, 5);
    expect(marquee().scrollLeft).toBe(0);
    expect(screen.getByRole("button", { name: "Pause" })).toHaveAttribute("aria-pressed", "false");
  });

  it("Play with nothing scrolled continues from where it paused, not from the start", async () => {
    setup(-250);
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    await userEvent.click(screen.getByRole("button", { name: "Play" }));
    expect(parseFloat(delay())).toBeCloseTo(-0.25 * DURATION, 5);
  });

  it("scrolling past one copy wraps the fraction", async () => {
    setup(0);
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    marquee().scrollLeft = 1250;
    await userEvent.click(screen.getByRole("button", { name: "Play" }));
    expect(parseFloat(delay())).toBeCloseTo(-0.25 * DURATION, 5);
  });

  it("leaving keyboard focus resumes from where the focused link scrolled to", async () => {
    setup(-200);
    await userEvent.tab();
    expect(screen.getByRole("link", { name: first.title })).toHaveFocus();
    expect(marquee().scrollLeft).toBe(200);
    marquee().scrollLeft = 400; // the browser scrolled a far link into view
    await userEvent.click(document.body);
    expect(parseFloat(delay())).toBeCloseTo(-0.4 * DURATION, 5);
    expect(marquee().scrollLeft).toBe(0);
  });

  it("focus leaving while paused stays still; the position is kept for Play", async () => {
    setup(-100);
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    await userEvent.tab({ shift: true }); // from the button back onto the last headline link
    marquee().scrollLeft = 600;
    await userEvent.click(document.body);
    expect(screen.getByRole("button", { name: "Play" })).toBeInTheDocument();
    expect(marquee().scrollLeft).toBe(600);
    await userEvent.click(screen.getByRole("button", { name: "Play" }));
    expect(parseFloat(delay())).toBeCloseTo(-0.6 * DURATION, 5);
  });
});
