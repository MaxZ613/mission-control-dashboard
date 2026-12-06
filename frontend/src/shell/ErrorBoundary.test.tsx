import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { takeConsoleCalls } from "@/test/console-guard";
import { AppCrash, AppErrorBoundary } from "./AppCrash";
import { ErrorBoundary } from "./ErrorBoundary";

function Boom({ error }: { error: unknown }): never {
  throw error;
}

/** What React itself logged for the caught error, dropped: the guard would fail the test otherwise. */
const ourLines = (label: string) => takeConsoleCalls().filter((line) => line.includes(`${label} crashed`));

describe("ErrorBoundary", () => {
  it("renders its children while nothing throws", () => {
    render(
      <ErrorBoundary label="Part" fallback={() => <p>fallback</p>}>
        <p>fine</p>
      </ErrorBoundary>,
    );
    expect(screen.getByText("fine")).toBeInTheDocument();
    expect(screen.queryByText("fallback")).not.toBeInTheDocument();
  });

  it("shows the fallback with the error's name, logs one line with the name only, and calls onCaught", () => {
    const onCaught = vi.fn();
    render(
      <ErrorBoundary label="Part" fallback={(name) => <p>fallback {name}</p>} onCaught={onCaught}>
        <Boom error={new RangeError("secret message")} />
      </ErrorBoundary>,
    );
    expect(screen.getByText("fallback RangeError")).toBeInTheDocument();
    expect(onCaught).toHaveBeenCalledExactlyOnceWith("RangeError");
    expect(ourLines("Part")).toEqual(["console.error: Part crashed: RangeError"]);
  });

  it("names anything that is not an Error plainly, and never prints it", () => {
    render(
      <ErrorBoundary label="Part" fallback={(name) => <p>fallback {name}</p>}>
        <Boom error="a secret string" />
      </ErrorBoundary>,
    );
    expect(screen.getByText("fallback Error")).toBeInTheDocument();
    expect(ourLines("Part")).toEqual(["console.error: Part crashed: Error"]);
  });
});

describe("the last-resort app screen", () => {
  it("shows a fixed sentence, the error's name and a Reload button, never the message", async () => {
    const user = userEvent.setup();
    const onReload = vi.fn();
    render(
      <AppErrorBoundary onReload={onReload}>
        <Boom error={new TypeError("private deadline name")} />
      </AppErrorBoundary>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Something went wrong");
    expect(screen.getByRole("alert")).toHaveTextContent("TypeError");
    expect(document.body).not.toHaveTextContent("private deadline name");
    await user.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledTimes(1);
    expect(ourLines("The app")).toEqual(["console.error: The app crashed: TypeError"]);
  });

  it("AppCrash reloads the page by default", async () => {
    const user = userEvent.setup();
    const reload = vi.fn();
    const original = window.location;
    Object.defineProperty(window, "location", { value: { reload }, configurable: true });
    try {
      render(<AppCrash errorName="Error" />);
      await user.click(screen.getByRole("button", { name: "Reload" }));
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, "location", { value: original, configurable: true });
    }
  });

  it("the default boundary (no onReload) also shows the screen", () => {
    render(
      <AppErrorBoundary>
        <Boom error={new Error("x")} />
      </AppErrorBoundary>,
    );
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    expect(ourLines("The app")).toHaveLength(1);
  });
});
