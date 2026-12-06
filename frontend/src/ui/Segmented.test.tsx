import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useState } from "react";
import { useSettings } from "@/settings";
import { Segmented } from "./Segmented";

const options = [
  { value: "a", label: "Off" },
  { value: "b", label: "Semi" },
  { value: "c", label: "Full" },
] as const;

/** jsdom has no layout: give each segment a fixed box (index * 100 from the left, 80 wide) from its label. */
const LEFTS: Record<string, number> = { Off: 4, Semi: 104, Full: 204 };
const WIDTHS: Record<string, number> = { Off: 80, Semi: 90, Full: 70 };

function mockLayout() {
  vi.spyOn(HTMLElement.prototype, "offsetLeft", "get").mockImplementation(function (this: HTMLElement) {
    return LEFTS[this.textContent] ?? 0;
  });
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (this: HTMLElement) {
    return WIDTHS[this.textContent] ?? 0;
  });
  vi.spyOn(HTMLElement.prototype, "offsetTop", "get").mockReturnValue(4);
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(40);
}

function Controlled() {
  const [value, setValue] = useStateValue();
  return <Segmented label="Mode" options={options} value={value} onValueChange={setValue} />;
}

function useStateValue() {
  return useState<(typeof options)[number]["value"]>("a");
}

function matchMedia(reduced: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: reduced && query.includes("reduce"),
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

describe("Segmented sliding indicator", () => {
  beforeEach(() => {
    mockLayout();
    useSettings.setState({ animateNumbers: true });
    matchMedia(false);
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("sits on the chosen segment's measured box, and is hidden from assistive tech", () => {
    render(<Controlled />);
    const indicator = screen.getByTestId("seg-indicator");
    expect(indicator).toHaveAttribute("aria-hidden", "true");
    expect(indicator.style.transform).toBe("translateX(4px)");
    expect(indicator.style.width).toBe("80px");
    expect(indicator.style.height).toBe("40px");
  });

  it("follows a click and an arrow key to the new segment's box", async () => {
    const user = userEvent.setup();
    render(<Controlled />);
    await user.click(screen.getByRole("radio", { name: "Full" }));
    expect(screen.getByTestId("seg-indicator").style.transform).toBe("translateX(204px)");
    expect(screen.getByTestId("seg-indicator").style.width).toBe("70px");
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("radio", { name: "Semi" })).toBeChecked();
    expect(screen.getByTestId("seg-indicator").style.transform).toBe("translateX(104px)");
    expect(screen.getByTestId("seg-indicator").style.width).toBe("90px");
  });

  it("slides after the first render but not on it", async () => {
    const user = userEvent.setup();
    render(<Controlled />);
    await waitFor(() => {
      expect(screen.getByTestId("seg-indicator").style.transition).toContain("transform");
    });
    await user.click(screen.getByRole("radio", { name: "Semi" }));
    expect(screen.getByTestId("seg-indicator").style.transition).toContain("transform");
  });

  it("is placed without a transition on the first render, and armed a frame later", async () => {
    render(<Controlled />);
    expect(screen.getByTestId("seg-indicator").style.transition).toBe("none");
    await waitFor(() => {
      expect(screen.getByTestId("seg-indicator").style.transition).toContain("transform");
    });
  });

  it("moves instantly under prefers-reduced-motion", async () => {
    matchMedia(true);
    const user = userEvent.setup();
    render(<Controlled />);
    await user.click(screen.getByRole("radio", { name: "Semi" }));
    expect(screen.getByTestId("seg-indicator").style.transition).toBe("none");
  });

  it("moves instantly when the Animations setting is off", async () => {
    useSettings.setState({ animateNumbers: false });
    const user = userEvent.setup();
    render(<Controlled />);
    await user.click(screen.getByRole("radio", { name: "Semi" }));
    expect(screen.getByTestId("seg-indicator").style.transition).toBe("none");
  });

  it("keeps the Radix roles and checked state", async () => {
    const user = userEvent.setup();
    render(<Controlled />);
    expect(screen.getByRole("radiogroup", { name: "Mode" })).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "Semi" }));
    expect(screen.getByRole("radio", { name: "Semi" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("radio", { name: "Semi" })).toHaveAttribute("data-state", "on");
  });
});
