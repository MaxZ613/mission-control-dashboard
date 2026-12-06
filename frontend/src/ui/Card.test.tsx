import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Card } from "./Card";
import styles from "./Card.module.css";

// wi-k: Card's header wraps (CSS: the DOM shape is checked here, the wrap in the browser, e2e/wi-j1 and wi-k), and a
// scrolling body with nothing focusable becomes a named tab stop. jsdom has no layout: the body's scrollHeight and
// clientHeight are stubbed, and the ResizeObserver is a stub whose callbacks the test fires.

const size = { scroll: 100, client: 100 };
const observers: (() => void)[] = [];
const saved = {
  ResizeObserver: globalThis.ResizeObserver,
  scroll: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollHeight"),
  client: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientHeight"),
};

beforeEach(() => {
  size.scroll = 100;
  size.client = 100;
  observers.length = 0;
  globalThis.ResizeObserver = class {
    constructor(callback: () => void) {
      observers.push(callback);
    }
    observe(): void {
      return undefined;
    }
    unobserve(): void {
      return undefined;
    }
    disconnect(): void {
      return undefined;
    }
  } as unknown as typeof ResizeObserver;
  const measured = (key: "scroll" | "client") => ({
    configurable: true,
    get(this: HTMLElement) {
      return this.hasAttribute("data-card-body") ? size[key] : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", measured("scroll"));
  Object.defineProperty(HTMLElement.prototype, "clientHeight", measured("client"));
});

afterEach(() => {
  globalThis.ResizeObserver = saved.ResizeObserver;
  for (const [key, descriptor] of [
    ["scrollHeight", saved.scroll],
    ["clientHeight", saved.client],
  ] as const) {
    if (descriptor === undefined) Reflect.deleteProperty(HTMLElement.prototype, key);
    else Object.defineProperty(HTMLElement.prototype, key, descriptor);
  }
});

/** Fires every ResizeObserver callback, as the browser does when the body or its content changes size. */
function resized(): void {
  act(() => {
    for (const fire of observers) fire();
  });
}

const body = () => document.querySelector<HTMLElement>("[data-card-body]") as HTMLElement;
const isTabStop = (el: HTMLElement) =>
  el.getAttribute("tabindex") === "0" && el.hasAttribute("role") && el.hasAttribute("aria-labelledby");

describe("Card: the header (wi-k)", () => {
  it("the title and the meta are the two items of Card's own header row, which carries the wrap", () => {
    render(<Card header={{ title: "Stage progress", meta: "3 projects" }}>x</Card>);
    const title = screen.getByRole("heading", { level: 2, name: "Stage progress" });
    const header = title.parentElement as HTMLElement;
    expect(header).toHaveClass(styles["header"] ?? "missing");
    expect([...header.children]).toEqual([title, screen.getByText("3 projects")]);
    expect(screen.getByText("3 projects")).toHaveClass(styles["meta"] ?? "missing");
    expect(header.parentElement).toBe(screen.getByRole("region", { name: "Stage progress" }));
  });
});

describe("Card: a scrolling body with nothing focusable is a tab stop (wi-k)", () => {
  it("a body that does not overflow gets no tab stop, role or name", () => {
    render(
      <Card header={{ title: "Log" }} scrollBody>
        <p>short</p>
      </Card>,
    );
    for (const name of ["tabindex", "role", "aria-labelledby", "aria-label"])
      expect(body()).not.toHaveAttribute(name);
    expect(document.querySelector("[hidden]")).toBeNull();
  });

  it("an overflowing body with nothing focusable: tabIndex 0, a group named after the title inside the card's region", () => {
    size.scroll = 300;
    render(
      <Card header={{ title: "Stage progress" }} scrollBody>
        <p>long</p>
      </Card>,
    );
    expect(body()).toHaveAttribute("tabindex", "0");
    // the card is the region named "Stage progress"; the body is a group with its own name, not a second such region
    expect(screen.getAllByRole("region")).toEqual([screen.getByRole("region", { name: "Stage progress" })]);
    expect(screen.getByRole("group", { name: "Stage progress content" })).toBe(body());
    const title = screen.getByRole("heading", { name: "Stage progress" });
    expect(body().getAttribute("aria-labelledby")?.split(" ")[0]).toBe(title.id);
    body().focus();
    expect(body()).toHaveFocus();
  });

  it("in a card that is not a landmark (a div) the body is the region", () => {
    size.scroll = 300;
    render(
      <Card as="div" header={{ title: "Older" }} scrollBody>
        <p>long</p>
      </Card>,
    );
    expect(screen.getByRole("region", { name: "Older content" })).toBe(body());
  });

  it("a card with no header names its body 'Card content'", () => {
    size.scroll = 300;
    render(
      <Card as="div" scrollBody>
        <p>long</p>
      </Card>,
    );
    expect(screen.getByRole("region", { name: "Card content" })).toBe(body());
  });

  it("an overflowing body with a focusable control needs no tab stop of its own; a disabled one does not count", () => {
    size.scroll = 300;
    const { rerender } = render(
      <Card header={{ title: "T" }} scrollBody>
        <button type="button">go</button>
      </Card>,
    );
    expect(body()).not.toHaveAttribute("tabindex");
    rerender(
      <Card header={{ title: "T" }} scrollBody>
        <button type="button" disabled>
          go
        </button>
      </Card>,
    );
    return waitFor(() => {
      expect(isTabStop(body())).toBe(true);
    });
  });

  it("the tab stop goes when a focusable child appears, and comes back when it goes", async () => {
    size.scroll = 300;
    const view = (link: boolean) => (
      <Card header={{ title: "T" }} scrollBody>
        <div>
          <p>text</p>
          {link && <a href="#x">more</a>}
        </div>
      </Card>
    );
    const { rerender } = render(view(false));
    expect(isTabStop(body())).toBe(true);
    rerender(view(true));
    await waitFor(() => {
      expect(body()).not.toHaveAttribute("tabindex");
    });
    expect(body()).not.toHaveAttribute("role");
    expect(body()).not.toHaveAttribute("aria-labelledby");
    rerender(view(false));
    await waitFor(() => {
      expect(isTabStop(body())).toBe(true);
    });
  });

  it("the tab stop goes when the overflow ends (a resize), and comes back when it overflows again", () => {
    size.scroll = 300;
    render(
      <Card header={{ title: "T" }} scrollBody>
        <p>text</p>
      </Card>,
    );
    expect(isTabStop(body())).toBe(true);
    size.client = 300;
    resized();
    for (const name of ["tabindex", "role", "aria-labelledby"]) expect(body()).not.toHaveAttribute(name);
    size.client = 120;
    resized();
    expect(isTabStop(body())).toBe(true);
  });

  it.each(["-1", "-2", "-10"])(
    "a control taken out of the tab order (tabindex %s) does not count (R-K-4)",
    (tabIndex) => {
      size.scroll = 300;
      render(
        <Card header={{ title: "T" }} scrollBody>
          <span tabIndex={Number(tabIndex)}>a</span>
          <button type="button" tabIndex={Number(tabIndex)}>
            b
          </button>
        </Card>,
      );
      expect(isTabStop(body())).toBe(true);
    },
  );

  it("a control inside a hidden or inert part of the body does not count", async () => {
    size.scroll = 300;
    const view = (shut: "hidden" | "inert" | null) => (
      <Card header={{ title: "T" }} scrollBody>
        <div hidden={shut === "hidden"} inert={shut === "inert"}>
          <button type="button">go</button>
        </div>
      </Card>
    );
    const { rerender } = render(view("hidden"));
    expect(isTabStop(body())).toBe(true);
    rerender(view(null));
    await waitFor(() => {
      expect(body()).not.toHaveAttribute("tabindex");
    });
    rerender(view("inert"));
    await waitFor(() => {
      expect(isTabStop(body())).toBe(true);
    });
  });

  it("while the body has the focus it keeps its tab stop (no focus lost to the page); on blur it is re-checked", async () => {
    size.scroll = 300;
    const view = (button: boolean) => (
      <>
        <Card header={{ title: "T" }} scrollBody>
          <p>text</p>
          {button && <button type="button">go</button>}
        </Card>
        <button type="button">outside</button>
      </>
    );
    const { rerender } = render(view(false));
    act(() => {
      body().focus();
    });
    rerender(view(true));
    size.client = 300; // and the overflow ends too
    resized();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    expect(body()).toHaveFocus();
    expect(body()).toHaveAttribute("tabindex", "0");
    act(() => {
      screen.getByRole("button", { name: "outside" }).focus();
    });
    await waitFor(() => {
      expect(body()).not.toHaveAttribute("tabindex");
    });
  });

  it("a card without scrollBody has no body to make a tab stop", () => {
    size.scroll = 300;
    render(<Card header={{ title: "T" }}>plain</Card>);
    expect(document.querySelector("[data-card-body]")).toBeNull();
    expect(document.querySelector("[tabindex]")).toBeNull();
  });
});
