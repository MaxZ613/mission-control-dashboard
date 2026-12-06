import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSize } from "./useWidth";

let notify: (() => void) | null = null;
let disconnected = 0;
let box = { width: 300, height: 140 };
const original = globalThis.ResizeObserver;

beforeEach(() => {
  disconnected = 0;
  box = { width: 300, height: 140 };
  globalThis.ResizeObserver = class {
    constructor(callback: ResizeObserverCallback) {
      notify = () => {
        callback([], this);
      };
    }
    observe(): void {
      return undefined;
    }
    unobserve(): void {
      return undefined;
    }
    disconnect(): void {
      disconnected += 1;
    }
  };
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({
    ...box,
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 0,
    bottom: 0,
    toJSON: () => ({}),
  }));
});
afterEach(() => {
  globalThis.ResizeObserver = original;
  notify = null;
  vi.restoreAllMocks();
});

function Probe() {
  const [ref, size] = useSize<HTMLDivElement>({ width: 360, height: 96 });
  return (
    <div ref={ref} data-testid="box">
      {`${String(size.width)}x${String(size.height)}`}
    </div>
  );
}

describe("useSize", () => {
  it("measures the element, and follows it when it grows or shrinks", () => {
    render(<Probe />);
    expect(screen.getByTestId("box")).toHaveTextContent("300x140");
    box = { width: 420, height: 200.4 };
    act(() => {
      notify?.();
    });
    expect(screen.getByTestId("box")).toHaveTextContent("420x200");
  });

  it("keeps the fallback where there is no layout (a zero box, as in jsdom)", () => {
    box = { width: 0, height: 0 };
    render(<Probe />);
    expect(screen.getByTestId("box")).toHaveTextContent("360x96");
  });

  it("does not re-render for a measure that did not change, and stops observing on unmount", () => {
    const { unmount } = render(<Probe />);
    act(() => {
      notify?.();
    });
    expect(screen.getByTestId("box")).toHaveTextContent("300x140");
    unmount();
    expect(disconnected).toBe(1);
  });
});
