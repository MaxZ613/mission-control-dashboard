import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Sparkline, type SparkPoint } from ".";
import { ANNOUNCE_DELAY_MS, nearestIndex, pointX } from "./Sparkline";

describe("Sparkline point maths", () => {
  it("pointX spreads points across the width and centres a single one", () => {
    expect(pointX(0, 5, 100)).toBe(0);
    expect(pointX(2, 5, 100)).toBe(50);
    expect(pointX(4, 5, 100)).toBe(100);
    expect(pointX(0, 1, 100)).toBe(50);
  });
  it("nearestIndex rounds to the closest point and clamps at both edges", () => {
    expect(nearestIndex(0, 100, 5)).toBe(0);
    expect(nearestIndex(24, 100, 5)).toBe(1); // point 1 is at 25
    expect(nearestIndex(37, 100, 5)).toBe(1);
    expect(nearestIndex(38, 100, 5)).toBe(2);
    expect(nearestIndex(100, 100, 5)).toBe(4);
    expect(nearestIndex(-30, 100, 5)).toBe(0);
    expect(nearestIndex(250, 100, 5)).toBe(4);
  });
  it("nearestIndex copes with a single point, an empty series and bad input", () => {
    expect(nearestIndex(80, 100, 1)).toBe(0);
    expect(nearestIndex(80, 100, 0)).toBe(-1);
    expect(nearestIndex(Number.NaN, 100, 5)).toBe(0);
    expect(nearestIndex(50, 0, 5)).toBe(0);
  });
});

const tip = (p: SparkPoint) => ({
  content: (
    <span>{`point ${String(p.index)} value ${String(p.value)} first ${String(p.first)} time ${String(p.time)}`}</span>
  ),
  text: `spoken ${String(p.index)}`,
});

function setup(props: { points?: number[]; times?: number[] } = {}) {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    left: 10,
    top: 0,
    width: 100,
    height: 40,
    right: 110,
    bottom: 40,
    x: 10,
    y: 0,
    toJSON: () => ({}),
  });
  render(
    <Sparkline
      points={props.points ?? [10, 20, 30, 20, 40]}
      width={100}
      height={40}
      aria-label="History"
      interactive={{ times: props.times ?? [100, 200, 300, 400, 500], tip }}
    />,
  );
  return screen.getByRole("group", { name: "History" });
}
const tipText = () => screen.queryByTestId("spark-tip")?.textContent ?? null;
const live = () => screen.getByTestId("spark-live");
const escapes = (spy: ReturnType<typeof vi.fn>) =>
  spy.mock.calls.filter(([event]) => (event as KeyboardEvent).key === "Escape").length;

describe("Sparkline interactive", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("is a focusable, labelled group; nothing shows until used", () => {
    const group = setup();
    expect(group).toHaveAttribute("tabindex", "0");
    expect(tipText()).toBeNull();
    expect(screen.queryByTestId("spark-guide")).toBeNull();
  });

  it("pointer move shows the guide, the dot and the tip of the nearest point; leave hides them", () => {
    const group = setup();
    fireEvent.pointerMove(group, { clientX: 10 + 50 });
    expect(tipText()).toBe("point 2 value 30 first 10 time 300");
    expect(screen.getByTestId("spark-guide")).toHaveAttribute("x1", "50");
    expect(group.querySelector("circle")).toHaveAttribute("cx", "50");
    fireEvent.pointerMove(group, { clientX: 10 + 99 });
    expect(tipText()).toBe("point 4 value 40 first 10 time 500");
    fireEvent.pointerLeave(group);
    expect(tipText()).toBeNull();
    expect(group.querySelector("circle")).toBeNull();
  });

  it("the card opens to the right of the point, and flips left past the middle", () => {
    const group = setup();
    fireEvent.pointerMove(group, { clientX: 10 + 20 });
    expect(screen.getByTestId("spark-tip").style.left).toBe("35px"); // x 25 + 10
    fireEvent.pointerMove(group, { clientX: 10 + 80 });
    const flipped = screen.getByTestId("spark-tip");
    expect(flipped.style.right).toBe("35px"); // 100 - 75 + 10
    expect(flipped.style.left).toBe("");
  });

  it("touch: a tap shows the tip, lifting the finger keeps it, a tap elsewhere (blur) hides it", () => {
    const group = setup();
    fireEvent.pointerDown(group, { clientX: 10 + 25, pointerType: "touch" });
    expect(tipText()).toContain("point 1");
    fireEvent.pointerLeave(group, { pointerType: "touch" });
    expect(tipText()).toContain("point 1");
    fireEvent.blur(group);
    expect(tipText()).toBeNull();
  });

  it("a pen leaving hides it like a mouse", () => {
    const group = setup();
    fireEvent.pointerMove(group, { clientX: 40, pointerType: "pen" });
    expect(tipText()).not.toBeNull();
    fireEvent.pointerLeave(group, { pointerType: "pen" });
    expect(tipText()).toBeNull();
  });

  it("keys: arrows start from the last point, move one at a time and stop at the ends", async () => {
    const user = userEvent.setup();
    setup();
    await user.tab();
    expect(tipText()).toBeNull(); // focus alone shows nothing
    await user.keyboard("{ArrowLeft}");
    expect(tipText()).toContain("point 4");
    await user.keyboard("{ArrowLeft}{ArrowLeft}");
    expect(tipText()).toContain("point 2");
    await user.keyboard("{ArrowRight}");
    expect(tipText()).toContain("point 3");
    await user.keyboard("{Home}");
    expect(tipText()).toContain("point 0");
    await user.keyboard("{ArrowLeft}");
    expect(tipText()).toContain("point 0");
    await user.keyboard("{End}{ArrowRight}");
    expect(tipText()).toContain("point 4");
  });

  it("ArrowRight with nothing shown starts at the last point; Home works after Esc", async () => {
    const user = userEvent.setup();
    setup();
    await user.tab();
    await user.keyboard("{ArrowRight}");
    expect(tipText()).toContain("point 4");
    await user.keyboard("{Escape}");
    expect(tipText()).toBeNull();
    await user.keyboard("{Home}");
    expect(tipText()).toContain("point 0");
  });

  it("Esc is swallowed only when a tip was open; other keys do nothing", async () => {
    const user = userEvent.setup();
    const onKey = vi.fn();
    document.addEventListener("keydown", onKey);
    setup();
    await user.tab();
    await user.keyboard("{Escape}");
    expect(escapes(onKey)).toBe(1); // nothing open: it bubbles on, to a dialog or menu
    await user.keyboard("{ArrowLeft}");
    onKey.mockClear();
    await user.keyboard("{Escape}");
    expect(tipText()).toBeNull();
    expect(escapes(onKey)).toBe(0); // swallowed
    await user.keyboard("a");
    expect(tipText()).toBeNull();
    document.removeEventListener("keydown", onKey);
  });

  it("announces only keyboard moves, after a short pause, and only the last of a burst", () => {
    vi.useFakeTimers();
    const group = setup();
    fireEvent.pointerMove(group, { clientX: 40 }); // point 1
    act(() => {
      vi.advanceTimersByTime(ANNOUNCE_DELAY_MS * 2);
    });
    expect(live()).toHaveTextContent(""); // hovering is not announced
    for (let i = 0; i < 3; i++) fireEvent.keyDown(group, { key: "ArrowRight" }); // 2, 3, 4
    act(() => {
      vi.advanceTimersByTime(ANNOUNCE_DELAY_MS - 1);
    });
    expect(live()).toHaveTextContent("");
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(live()).toHaveTextContent("spoken 4");
    expect(live()).toHaveAttribute("aria-live", "polite");
  });

  it("leaving clears what was announced", () => {
    vi.useFakeTimers();
    const group = setup();
    fireEvent.keyDown(group, { key: "Home" });
    act(() => {
      vi.advanceTimersByTime(ANNOUNCE_DELAY_MS);
    });
    expect(live()).toHaveTextContent("spoken 0");
    fireEvent.blur(group);
    expect(live()).toHaveTextContent("");
    expect(tipText()).toBeNull();
  });

  it("with times of another length the point has no time", () => {
    const group = setup({ times: [1, 2] });
    fireEvent.pointerMove(group, { clientX: 10 });
    expect(tipText()).toContain("time null");
  });

  it("non-finite points are dropped together with their times", () => {
    const group = setup({ points: [1, Number.NaN, 3], times: [100, 200, 300] });
    fireEvent.keyDown(group, { key: "End" });
    expect(tipText()).toBe("point 1 value 3 first 1 time 300");
    fireEvent.keyDown(group, { key: "Home" });
    expect(tipText()).toBe("point 0 value 1 first 1 time 100");
  });

  it("a single point can be inspected too", () => {
    const group = setup({ points: [7], times: [100] });
    fireEvent.keyDown(group, { key: "End" });
    expect(tipText()).toBe("point 0 value 7 first 7 time 100");
    expect(group.querySelector("circle")).toHaveAttribute("cx", "50");
  });

  it("an empty series, or no label, stays a plain non-interactive chart", () => {
    const empty = render(<Sparkline points={[]} aria-label="Empty" interactive={{ tip }} />);
    expect(screen.getByRole("img", { name: "Empty" })).toBeInTheDocument();
    expect(screen.queryByRole("group")).toBeNull();
    empty.unmount();
    const unlabelled = render(<Sparkline points={[1, 2]} interactive={{ tip }} />);
    expect(unlabelled.container.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
    expect(screen.queryByRole("group")).toBeNull();
  });

  it("the plain chart is unchanged: an image that is not focusable and shows no tip", () => {
    render(<Sparkline points={[1, 2, 3]} aria-label="Plain" />);
    const image = screen.getByRole("img", { name: "Plain" });
    expect(image).not.toHaveAttribute("tabindex");
    fireEvent.pointerMove(image, { clientX: 5 });
    expect(screen.queryByTestId("spark-tip")).toBeNull();
  });

  it("unmounting with an announcement pending is quiet", () => {
    vi.useFakeTimers();
    const group = setup();
    fireEvent.keyDown(group, { key: "End" });
    cleanup();
    expect(() => {
      vi.advanceTimersByTime(ANNOUNCE_DELAY_MS * 2);
    }).not.toThrow();
  });
});
