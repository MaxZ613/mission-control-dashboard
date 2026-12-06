import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { COPIED, COPY_LABEL, CopySetupPrompt, NOT_COPIED, NOTE_MS } from "./CopySetupPrompt";
import { setupPrompt, type SetupMissing } from "./setupPrompt";

/** jsdom has no clipboard: each test puts in its own (`undefined` for an insecure page), and this takes it out again. */
function setClipboard(clipboard: Pick<Clipboard, "writeText"> | undefined): void {
  Object.defineProperty(navigator, "clipboard", { value: clipboard, configurable: true, writable: true });
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "clipboard");
});

/** Renders the button with `navigator.clipboard.writeText` answered by `write` (default: it succeeds). */
function show(
  write: (text: string) => Promise<void> = () => Promise.resolve(),
  missing: SetupMissing = "both",
) {
  const spy = vi.fn(write);
  setClipboard({ writeText: spy });
  const view = render(<CopySetupPrompt missing={missing} />);
  return { spy, unmount: view.unmount, button: screen.getByRole("button", { name: COPY_LABEL }) };
}

/** A click with the fake clock on (userEvent waits on timers, so these tests click directly), then the write settles. */
async function click(button: HTMLElement): Promise<void> {
  fireEvent.click(button);
  await act(async () => {
    await Promise.resolve();
  });
}

const note = () => screen.getByRole("status");

describe("the Copy setup prompt button", () => {
  it("is named for what it copies, and shows no note and never the prompt", () => {
    const { button } = show();
    expect(button).toHaveAccessibleName("Copy setup prompt");
    expect(note()).toHaveTextContent("");
    expect(document.body.textContent).not.toContain("Mission Control dashboard");
  });

  it.each(["progress", "record", "both"] as const)(
    "(wi-j1) asked for %s, a click copies the prompt for that alone",
    async (missing) => {
      const { spy, button } = show(undefined, missing);
      await click(button);
      expect(spy).toHaveBeenCalledWith(setupPrompt(missing));
      expect(button).toHaveAccessibleName("Copy setup prompt");
    },
  );

  it("a click copies exactly the prompt and says Copied, and the note clears after a moment", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { spy, button } = show();
    await click(button);
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith(setupPrompt("both"));
    expect(note()).toHaveTextContent(COPIED);
    expect(document.body.textContent).not.toContain("Mission Control dashboard"); // the copied text is never shown
    act(() => {
      vi.advanceTimersByTime(NOTE_MS - 1);
    });
    expect(note()).toHaveTextContent(COPIED);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(note()).toHaveTextContent("");
  });

  it("a second click restarts the moment, so the note does not vanish early", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { button } = show();
    await click(button);
    act(() => {
      vi.advanceTimersByTime(NOTE_MS - 500);
    });
    await click(button);
    act(() => {
      vi.advanceTimersByTime(NOTE_MS - 1);
    });
    expect(note()).toHaveTextContent(COPIED);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(note()).toHaveTextContent("");
  });

  it("a refused write says Couldn't copy, and that clears too", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { button } = show(() => Promise.reject(new Error("denied")));
    await click(button);
    expect(note()).toHaveTextContent(NOT_COPIED);
    act(() => {
      vi.advanceTimersByTime(NOTE_MS);
    });
    expect(note()).toHaveTextContent("");
  });

  it("no clipboard at all (an insecure page) says Couldn't copy rather than throwing", async () => {
    const { button } = show();
    setClipboard(undefined);
    await click(button);
    expect(note()).toHaveTextContent(NOT_COPIED);
  });

  it("a copy after a refusal says Copied again", async () => {
    const { spy, button } = show(() => Promise.reject(new Error("denied")));
    await click(button);
    expect(note()).toHaveTextContent(NOT_COPIED);
    spy.mockImplementation(() => Promise.resolve());
    await click(button);
    expect(note()).toHaveTextContent(COPIED);
  });

  it.each([
    ["Enter", "{Enter}"],
    ["Space", " "],
  ])("works by keyboard (%s)", async (_name, key) => {
    const user = userEvent.setup(); // (it installs its own clipboard stub: show() replaces it after)
    const { spy, button } = show();
    await user.tab();
    expect(button).toHaveFocus();
    await user.keyboard(key);
    expect(spy).toHaveBeenCalledWith(setupPrompt("both"));
    expect(await screen.findByText(COPIED)).toBeInTheDocument();
  });

  it("starts no timer when the write settles after it went away (review R5)", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let settle: () => void = () => undefined;
    const { button, unmount } = show(
      () =>
        new Promise<void>((resolve) => {
          settle = resolve;
        }),
    );
    fireEvent.click(button);
    unmount();
    await act(async () => {
      settle();
      await Promise.resolve();
    });
    expect(vi.getTimerCount()).toBe(0);
  });

  it("leaves no timer behind when it goes away mid-note", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { button, unmount } = show();
    await click(button);
    const withNote = vi.getTimerCount();
    expect(withNote).toBeGreaterThan(0);
    unmount();
    expect(vi.getTimerCount()).toBe(withNote - 1);
  });
});
