import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ArcGauge, MiniBars, ProgressBar, Ring, Sparkline } from ".";
import { clamp, finiteOnly, gradientId } from "./num";

const CIRCUMFERENCE = 2 * Math.PI * 42;
const BAD = [Number.NaN, Infinity, -Infinity];

/** The dash length of the drawn part of a ring or gauge, from its stroke-dasharray. */
function dash(container: HTMLElement): number {
  const el = container.querySelector("[stroke-dasharray]");
  // No sweep element at all means nothing is drawn: no round-cap dot at zero.
  if (el === null) return 0;
  return Number((el.getAttribute("stroke-dasharray") ?? "").split(" ")[0]);
}

function noNaN(container: HTMLElement) {
  expect(container.innerHTML).not.toMatch(/NaN|Infinity/);
}

describe("Ring", () => {
  it.each([
    [0, 0],
    [50, CIRCUMFERENCE / 2],
    [100, CIRCUMFERENCE],
    [150, CIRCUMFERENCE],
    [-20, 0],
  ])("value %d draws a dash of %f", (value, expected) => {
    const { container } = render(<Ring value={value} />);
    expect(dash(container)).toBeCloseTo(expected, 1);
  });

  it("is a named image with its label in the centre, and shows the rounded percentage by default", () => {
    const { container } = render(<Ring value={71.4} aria-label="Memory" />);
    expect(screen.getByRole("img", { name: "Memory" })).toBeInTheDocument();
    expect(container).toHaveTextContent("71%");
    render(<Ring value={23} label="23%" aria-label="CPU" />);
    expect(screen.getByRole("img", { name: "CPU" })).toHaveTextContent("23%");
  });

  it("is hidden from assistive tech without a label", () => {
    render(<Ring value={10} />);
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("never emits NaN or Infinity: NaN counts as 0, infinities clamp", () => {
    for (const value of BAD) {
      const { container } = render(<Ring value={value} />);
      noNaN(container);
      expect(dash(container)).toBeCloseTo(value === Infinity ? CIRCUMFERENCE : 0, 1);
    }
  });

  it("draws no sweep (so no round-cap dot) at zero", () => {
    expect(render(<Ring value={0} />).container.querySelector("[stroke-dasharray]")).toBeNull();
    expect(
      render(<ArcGauge value={0} max={10} label="x" />).container.querySelector("[stroke-dasharray]"),
    ).toBeNull();
  });

  it("turns the transition off with animate={false}", () => {
    const { container } = render(<Ring value={50} animate={false} />);
    expect(container.querySelector("svg")).toHaveAttribute("data-animate", "false");
  });
});

describe("ArcGauge", () => {
  it("draws the arc in the gradient, or in one solid token colour when given a tone", () => {
    const { container, rerender } = render(<ArcGauge value={5} max={10} label="x" />);
    expect(container.querySelector("path[stroke-dasharray]")?.getAttribute("stroke")).toMatch(/^url\(#/);
    rerender(<ArcGauge value={5} max={10} label="x" tone="amber" />);
    expect(container.querySelector("path[stroke-dasharray]")?.getAttribute("stroke")).toBe("var(--amber)");
  });

  it.each([
    [0, 1000, 0],
    [500, 1000, 50],
    [1000, 1000, 100],
    [5000, 1000, 100],
    [-5, 1000, 0],
  ])("value %d of max %d fills %d%% of the arc", (value, max, expected) => {
    const { container } = render(<ArcGauge value={value} max={max} label="x" />);
    expect(dash(container)).toBe(expected);
  });

  it("shows the centre and sub labels in a named image", () => {
    render(<ArcGauge value={412_000} max={1_000_000} label="412K" sub="TPM" aria-label="API usage" />);
    const gauge = screen.getByRole("img", { name: "API usage" });
    expect(gauge).toHaveTextContent("412K");
    expect(gauge).toHaveTextContent("TPM");
  });

  it("draws an empty gauge when max is 0, negative or non-finite, and never NaN", () => {
    for (const max of [0, -1, ...BAD]) {
      const { container } = render(<ArcGauge value={50} max={max} label="x" />);
      noNaN(container);
      expect(dash(container)).toBe(0);
    }
    for (const value of BAD) {
      const { container } = render(<ArcGauge value={value} max={100} label="x" />);
      noNaN(container);
    }
  });
});

function linePath(container: HTMLElement): string {
  return container.querySelector("path[d]")?.getAttribute("d") ?? "";
}

describe("Sparkline", () => {
  it("scales min to max across the width, with the minimum at the bottom", () => {
    const { container } = render(<Sparkline points={[1, 3, 2]} width={100} height={40} />);
    expect(linePath(container)).toBe("M0 38 L50 2 L100 20");
  });

  it("draws a flat series, and a single point, as a centred line", () => {
    expect(linePath(render(<Sparkline points={[5, 5, 5]} width={100} height={40} />).container)).toBe(
      "M0 20 L50 20 L100 20",
    );
    expect(linePath(render(<Sparkline points={[7]} width={100} height={40} />).container)).toBe(
      "M0 20 L100 20",
    );
  });

  it("draws nothing for an empty series or one with no finite points", () => {
    for (const points of [[], BAD]) {
      const { container } = render(<Sparkline points={points} />);
      expect(container.querySelector("path")).toBeNull();
    }
  });

  it("drops NaN and infinite points instead of emitting them", () => {
    const { container } = render(<Sparkline points={[1, Number.NaN, 3, Infinity]} width={100} height={40} />);
    noNaN(container);
    expect(linePath(container)).toBe("M0 38 L100 2");
  });

  it("adds a filled area only when asked, and is labelled when given a label", () => {
    const withArea = render(<Sparkline points={[1, 2]} area aria-label="VOO trend" />);
    expect(withArea.container.querySelectorAll("path")).toHaveLength(2);
    expect(screen.getByRole("img", { name: "VOO trend" })).toBeInTheDocument();
    const without = render(<Sparkline points={[1, 2]} color="red" />);
    expect(without.container.querySelectorAll("path")).toHaveLength(1);
  });
});

describe("MiniBars", () => {
  it("scales heights to the largest value", () => {
    const { container } = render(<MiniBars values={[10, 5, 0]} width={30} height={34} gap={0} />);
    const heights = [...container.querySelectorAll("rect")].map((rect) =>
      Number(rect.getAttribute("height")),
    );
    expect(heights).toEqual([34, 17, 0]);
  });

  it("draws empty bars, never NaN, for all zeros, negatives and non-finite values", () => {
    const { container } = render(<MiniBars values={[0, 0, 0]} />);
    noNaN(container);
    expect(container.querySelectorAll("rect")).toHaveLength(3);
    const mixed = render(<MiniBars values={[-1, ...BAD, 4]} />);
    noNaN(mixed.container);
    const heights = [...mixed.container.querySelectorAll("rect")].map((rect) =>
      Number(rect.getAttribute("height")),
    );
    expect(heights).toEqual([0, 0, 0, 0, 34]);
  });

  it("draws nothing for an empty list", () => {
    const { container } = render(<MiniBars values={[]} />);
    noNaN(container);
    expect(container.querySelectorAll("rect")).toHaveLength(0);
  });

  it("fits twenty bars with 3px gaps into the width", () => {
    const { container } = render(
      <MiniBars values={Array.from({ length: 20 }, (_, i) => i + 1)} width={120} />,
    );
    const rects = [...container.querySelectorAll("rect")];
    expect(rects).toHaveLength(20);
    const last = rects[19];
    expect(Number(last?.getAttribute("x")) + Number(last?.getAttribute("width"))).toBeCloseTo(120, 1);
  });
});

describe("ProgressBar", () => {
  it("exposes progressbar semantics and clamps the value", () => {
    const { rerender } = render(<ProgressBar value={42.4} aria-label="Disk" />);
    const bar = screen.getByRole("progressbar", { name: "Disk" });
    expect(bar).toHaveAttribute("aria-valuenow", "42");
    expect(bar).toHaveAttribute("aria-valuemin", "0");
    expect(bar).toHaveAttribute("aria-valuemax", "100");
    rerender(<ProgressBar value={250} aria-label="Disk" />);
    expect(bar).toHaveAttribute("aria-valuenow", "100");
    for (const value of [Number.NaN, -3, -Infinity]) {
      rerender(<ProgressBar value={value} aria-label="Disk" tone="red" animate={false} />);
      expect(bar).toHaveAttribute("aria-valuenow", "0");
    }
  });
});

describe("gradient ids", () => {
  it("are unique when several charts render at once, and safe inside url(#...)", () => {
    const { container } = render(
      <>
        <Ring value={20} />
        <Ring value={90} />
        <ArcGauge value={1} max={2} label="a" />
        <ArcGauge value={1} max={2} label="b" />
        <MiniBars values={[1, 2]} />
        <MiniBars values={[1, 2]} />
      </>,
    );
    const ids = [...container.querySelectorAll("linearGradient")].map((el) => el.id);
    expect(ids).toHaveLength(6);
    expect(new Set(ids).size).toBe(6);
    for (const id of ids) {
      expect(id).toMatch(/^[a-zA-Z0-9_-]+$/);
      expect(container.querySelector(`[fill="url(#${id})"], [stroke="url(#${id})"]`)).not.toBeNull();
    }
  });
});

describe("number helpers", () => {
  it("clamp, finiteOnly and gradientId follow the stated rules", () => {
    expect(clamp(5, 0, 3)).toBe(3);
    expect(clamp(Number.NaN, 2, 3)).toBe(2);
    expect(clamp(-Infinity, 0, 3)).toBe(0);
    expect(finiteOnly([1, Number.NaN, Infinity, 2])).toEqual([1, 2]);
    expect(gradientId(":r1a:", "ring")).toBe("ring-r1a");
  });
});
