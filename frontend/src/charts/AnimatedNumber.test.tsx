import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSettings } from "@/settings";
import { PrivacyProvider, type PrivacyLevel } from "@/widgets/privacy";
import { AnimatedNumber, FAST_GLIDE_MS, GLIDE_MS } from "./AnimatedNumber";
import { ArcGauge } from "./ArcGauge";
import { Ring } from "./Ring";

// A manual requestAnimationFrame: tests decide when a frame happens and what time it reports.
let frames: Map<number, FrameRequestCallback>;
let nextId: number;
let clock: number;

function flush(ms: number): void {
  clock += ms;
  const due = [...frames.entries()];
  frames.clear();
  act(() => {
    for (const [, callback] of due) callback(clock);
  });
}

beforeEach(() => {
  frames = new Map();
  nextId = 1;
  clock = 1000;
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.set(nextId, callback);
    return nextId++;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => {
    frames.delete(id);
  });
  useSettings.setState({ animateNumbers: true });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

const fmt = (n: number) => `${String(Math.round(n))} units`;
const View = ({
  value,
  level = "off",
  mask = "amounts",
}: {
  value: number;
  level?: PrivacyLevel;
  mask?: "amounts" | "names";
}) => (
  <PrivacyProvider level={level}>
    <p data-testid="out">
      <AnimatedNumber value={value} format={fmt} mask={mask} />
    </p>
  </PrivacyProvider>
);
const shownNumber = (): number => Number.parseInt(screen.getByTestId("out").textContent, 10);
/** The text a screen reader gets: everything that is not aria-hidden. */
function accessibleText(): string {
  const clone = screen.getByTestId("out").cloneNode(true) as HTMLElement;
  for (const hidden of clone.querySelectorAll("[aria-hidden='true']")) hidden.remove();
  return clone.textContent;
}

describe("AnimatedNumber", () => {
  it("shows the value at once on the first render, with no frame requested (no count-up from zero)", () => {
    render(<View value={80} />);
    expect(screen.getByTestId("out")).toHaveTextContent("80 units");
    expect(frames.size).toBe(0);
  });

  it("glides to a new value and reaches it exactly, ending with plain text", () => {
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    expect(screen.getByTestId("out")).toHaveTextContent("0 units");
    flush(0); // the first frame is the start
    flush(GLIDE_MS / 2);
    // The visible text holds the hidden final value and the moving digits; read the moving ones.
    const moving = screen.getByTestId("out").querySelector("[aria-hidden='true']")?.textContent ?? "";
    const mid = Number.parseInt(moving, 10);
    expect(mid).toBeGreaterThan(50); // ease-out: past halfway at half the time
    expect(mid).toBeLessThan(100);
    flush(GLIDE_MS);
    expect(screen.getByTestId("out")).toHaveTextContent(/^100 units$/);
    expect(frames.size).toBe(0);
  });

  it("the accessible text is the final value on every frame, and the moving digits are aria-hidden", () => {
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    for (const step of [0, 100, 100, 100, 300]) {
      flush(step);
      expect(accessibleText()).toBe("100 units");
    }
  });

  it("a new value mid-glide starts from what is displayed, not from the old target", () => {
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    flush(0);
    flush(GLIDE_MS / 2);
    const mid = Number.parseInt(
      screen.getByTestId("out").querySelector("[aria-hidden='true']")?.textContent ?? "",
      10,
    );
    rerender(<View value={0} />);
    expect(frames.size).toBe(1); // the old glide's frame was cancelled: one glide at a time
    flush(0);
    flush(1);
    const after = Number.parseInt(
      screen.getByTestId("out").querySelector("[aria-hidden='true']")?.textContent ?? "",
      10,
    );
    expect(Math.abs(after - mid)).toBeLessThan(10); // continues from the middle: no jump to 100 or to 0
    flush(GLIDE_MS * 2);
    expect(screen.getByTestId("out")).toHaveTextContent(/^0 units$/);
  });

  it("cancels its frame on unmount", () => {
    const { rerender, unmount } = render(<View value={0} />);
    rerender(<View value={100} />);
    expect(frames.size).toBe(1);
    unmount();
    expect(frames.size).toBe(0);
  });

  it("shows the value at once when the Animations setting is off", () => {
    useSettings.setState({ animateNumbers: false });
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    expect(shownNumber()).toBe(100);
    expect(frames.size).toBe(0);
  });

  it("shows the value at once with prefers-reduced-motion", () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query.includes("prefers-reduced-motion"),
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }));
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    expect(shownNumber()).toBe(100);
    expect(frames.size).toBe(0);
  });

  it("does not glide to or from a value that is not finite", () => {
    const { rerender } = render(<View value={5} />);
    rerender(<View value={Number.NaN} />);
    expect(frames.size).toBe(0);
    rerender(<View value={7} />);
    expect(frames.size).toBe(0);
    expect(shownNumber()).toBe(7);
  });

  it.each(["semi", "full"] as const)(
    "at %s a private (names) number never shows a digit, at any frame of a change",
    (level) => {
      const { rerender } = render(<View value={0} level={level} mask="names" />);
      rerender(<View value={123456} level={level} mask="names" />);
      for (const step of [0, 50, 100, 200, 400, 800]) {
        flush(step);
        expect(screen.getByTestId("out").textContent).toBe("");
        expect(screen.getByRole("img", { name: "hidden" })).toBeInTheDocument();
      }
    },
  );

  it("an amount is masked at full, but at semi it is shown (and glides) like any number", () => {
    const full = render(<View value={0} level="full" />);
    full.rerender(<View value={123456} level="full" />);
    flush(0);
    flush(100);
    expect(screen.getByTestId("out").textContent).toBe("");
    full.unmount();
    const view = render(<View value={0} level="semi" />);
    view.rerender(<View value={123456} level="semi" />);
    expect(accessibleText()).toBe("123456 units");
    expect(screen.getByTestId("out").querySelector("[aria-hidden='true']")?.textContent).toBe("0 units");
  });

  it("a number that is not private is untouched by the masking levels", () => {
    render(
      <PrivacyProvider level="full">
        <p data-testid="out">
          <AnimatedNumber value={9} format={fmt} />
        </p>
      </PrivacyProvider>,
    );
    expect(screen.getByTestId("out")).toHaveTextContent("9 units");
  });
});

describe("glide duration", () => {
  const Fast = ({ value }: { value: number }) => (
    <p data-testid="out">
      <AnimatedNumber value={value} format={fmt} duration={FAST_GLIDE_MS} />
    </p>
  );
  it("the fast glide is shorter than the default and ends exactly at its own duration", () => {
    expect(FAST_GLIDE_MS).toBe(200);
    expect(FAST_GLIDE_MS).toBeLessThan(GLIDE_MS);
    const { rerender } = render(<Fast value={0} />);
    rerender(<Fast value={100} />);
    flush(0);
    flush(FAST_GLIDE_MS - 1);
    expect(screen.getByTestId("out").querySelector("[aria-hidden='true']")).not.toBeNull(); // still moving
    flush(1);
    expect(screen.getByTestId("out")).toHaveTextContent(/^100 units$/);
    expect(frames.size).toBe(0);
  });
  it("the default duration is still 500 ms (a slow source is not rushed)", () => {
    const { rerender } = render(<View value={0} />);
    rerender(<View value={100} />);
    flush(0);
    flush(FAST_GLIDE_MS);
    expect(screen.getByTestId("out").querySelector("[aria-hidden='true']")).not.toBeNull();
    flush(GLIDE_MS - FAST_GLIDE_MS);
    expect(screen.getByTestId("out")).toHaveTextContent(/^100 units$/);
  });
  it("a duration of 0 shows the value at once (no NaN frame)", () => {
    const { rerender } = render(
      <p data-testid="out">
        <AnimatedNumber value={0} format={fmt} duration={0} />
      </p>,
    );
    rerender(
      <p data-testid="out">
        <AnimatedNumber value={100} format={fmt} duration={0} />
      </p>,
    );
    expect(screen.getByTestId("out")).toHaveTextContent(/^100 units$/);
    expect(frames.size).toBe(0);
  });
  it("Ring takes glideMs", () => {
    const { rerender } = render(<Ring value={20} glideMs={FAST_GLIDE_MS} aria-label="CPU 80 percent" />);
    rerender(<Ring value={80} glideMs={FAST_GLIDE_MS} aria-label="CPU 80 percent" />);
    flush(0);
    flush(FAST_GLIDE_MS);
    expect(screen.getByRole("img").querySelector("text")).toHaveTextContent("80%");
  });
  it("ArcGauge takes glideMs", () => {
    const f = (n: number) => `${String(Math.round(n))}K`;
    const { rerender } = render(
      <ArcGauge value={100} max={1000} label="100K" format={f} glideMs={FAST_GLIDE_MS} />,
    );
    rerender(<ArcGauge value={500} max={1000} label="500K" format={f} glideMs={FAST_GLIDE_MS} />);
    flush(0);
    flush(FAST_GLIDE_MS);
    expect(document.querySelector("text")).toHaveTextContent("500K");
  });
});

describe("Ring and ArcGauge centre text", () => {
  it("the Ring's text glides while its aria-label already says the final value", () => {
    const { rerender } = render(<Ring value={20} aria-label="CPU 80 percent" />);
    rerender(<Ring value={80} aria-label="CPU 80 percent" />);
    flush(0);
    flush(GLIDE_MS / 4);
    expect(screen.getByRole("img", { name: "CPU 80 percent" })).toBeInTheDocument();
    const mid = Number.parseInt(screen.getByRole("img").querySelector("text")?.textContent ?? "", 10);
    expect(mid).toBeGreaterThan(20);
    expect(mid).toBeLessThan(80);
    flush(GLIDE_MS * 2);
    expect(screen.getByRole("img").querySelector("text")).toHaveTextContent("80%");
  });

  it("the ArcGauge text follows `format` and reaches the final label", () => {
    const f = (n: number) => `${String(Math.round(n))}K`;
    const { rerender } = render(
      <ArcGauge value={100} max={1000} label="100K" format={f} aria-label="Rate 100K" />,
    );
    rerender(<ArcGauge value={500} max={1000} label="500K" format={f} aria-label="Rate 500K" />);
    flush(0);
    flush(GLIDE_MS / 2);
    const mid = Number.parseInt(screen.getByRole("img").querySelector("text")?.textContent ?? "", 10);
    expect(mid).toBeGreaterThan(100);
    expect(mid).toBeLessThan(500);
    flush(GLIDE_MS * 2);
    expect(screen.getByRole("img").querySelector("text")).toHaveTextContent("500K");
  });
});
