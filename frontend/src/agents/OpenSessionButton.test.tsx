import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NowContext } from "@/widgets/clock";
import { COPIED, NOT_COPIED, NOT_OPENED, OpenSessionButton, UNSUPPORTED_NOTE } from "./OpenSessionButton";
import {
  recordingOpener,
  setSessionOpener,
  UNSUPPORTED_MS,
  useSessionSupport,
  type SessionLog,
  type SessionOpener,
} from "./session";

const ID = "local_0a1b2c3d-0000-4000-8000-00000000abcd";
const SESSION = { title: null, project: "Orion", kind: "claude-code", started: null };
let log: SessionLog;

beforeEach(() => {
  log = { opened: [], answer: "opened" };
  setSessionOpener(recordingOpener(log));
  useSessionSupport.setState({ unsupportedAt: 0 });
});
afterEach(() => {
  setSessionOpener(undefined);
});

function show(props: Partial<Parameters<typeof OpenSessionButton>[0]> = {}, now?: number) {
  const ui = <OpenSessionButton desktopId={ID} session={SESSION} {...props} />;
  return render(now === undefined ? ui : <NowContext value={now}>{ui}</NowContext>);
}

describe("Open in Claude", () => {
  it.each([null, "", "local_x", `https://example.com/${ID}`, `${ID}/..`])(
    "is not there without a desktop id of the right shape (%j): no guessed link",
    (desktopId) => {
      show({ desktopId });
      expect(screen.queryByRole("button")).not.toBeInTheDocument();
    },
  );

  it("hands the row's id, and only the id, to the opener", async () => {
    const user = userEvent.setup();
    show();
    await user.click(screen.getByRole("button", { name: "Open in Claude" }));
    expect(log.opened).toEqual([ID]);
    expect(screen.getByRole("button", { name: "Open in Claude" })).toBeEnabled();
    expect(screen.getByRole("status")).toHaveTextContent("");
  });

  it("is an icon button with the same name on a board row", async () => {
    const user = userEvent.setup();
    show({ compact: true });
    const button = screen.getByRole("button", { name: "Open in Claude" });
    expect(button).toHaveAttribute("title", "Open in Claude");
    await user.click(button);
    expect(log.opened).toEqual([ID]);
  });

  it("says so when the Rust side refused the id", async () => {
    const user = userEvent.setup();
    log.answer = "invalid";
    show();
    await user.click(screen.getByRole("button", { name: "Open in Claude" }));
    expect(await screen.findByText(NOT_OPENED)).toBeInTheDocument();
  });

  it("is disabled while the opener answers", async () => {
    let finish: (value: "opened") => void = () => undefined;
    const slow: SessionOpener = {
      open: () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    };
    setSessionOpener(slow);
    const user = userEvent.setup();
    show();
    await user.click(screen.getByRole("button", { name: "Open in Claude" }));
    expect(screen.getByRole("button", { name: "Open in Claude" })).toBeDisabled();
    await act(async () => {
      finish("opened");
      await Promise.resolve();
    });
    expect(screen.getByRole("button", { name: "Open in Claude" })).toBeEnabled();
  });
});

describe("without a handler: Copy session name", () => {
  it("an unsupported answer turns every button into Copy session name, with the note", async () => {
    const user = userEvent.setup();
    log.answer = "unsupported";
    show();
    render(<OpenSessionButton desktopId={ID} session={SESSION} compact />);
    await user.click(screen.getAllByRole("button", { name: "Open in Claude" })[0] as HTMLElement);
    const copies = await screen.findAllByRole("button", { name: "Copy session name" });
    expect(copies).toHaveLength(2);
    expect(screen.getByText(UNSUPPORTED_NOTE)).toBeInTheDocument();
    expect(copies[1]).toHaveAttribute("title", `Copy session name: ${UNSUPPORTED_NOTE}`);
  });

  it("a compact button that turned into Copy says why in its hidden status (review R4)", async () => {
    const user = userEvent.setup();
    log.answer = "unsupported";
    show({ compact: true });
    await user.click(screen.getByRole("button", { name: "Open in Claude" }));
    expect(await screen.findByRole("button", { name: "Copy session name" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(UNSUPPORTED_NOTE);
  });

  it("copies the title, else the project and the start time, and says Copied", async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText");
    useSessionSupport.setState({ unsupportedAt: 1_000 });
    const started = "2026-11-16T10:00:00.000Z";
    show({ session: { ...SESSION, started } }, 2_000);
    await user.click(screen.getByRole("button", { name: "Copy session name" }));
    expect(write).toHaveBeenCalledWith(expect.stringMatching(/^Orion, started /));
    expect(await screen.findByText(COPIED)).toBeInTheDocument();
    expect(log.opened).toEqual([]); // copying opens nothing
  });

  it("says when the copy failed", async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
    useSessionSupport.setState({ unsupportedAt: 1_000 });
    show({ session: { ...SESSION, title: "A title" } }, 2_000);
    await user.click(screen.getByRole("button", { name: "Copy session name" }));
    expect(await screen.findByText(NOT_COPIED)).toBeInTheDocument();
  });

  it("goes back to Open once the unsupported answer is old (the handler may be back after an update)", () => {
    useSessionSupport.setState({ unsupportedAt: 1_000 });
    const { unmount } = show({}, 1_000 + UNSUPPORTED_MS - 1);
    expect(screen.getByRole("button", { name: "Copy session name" })).toBeInTheDocument();
    unmount();
    show({}, 1_000 + UNSUPPORTED_MS);
    expect(screen.getByRole("button", { name: "Open in Claude" })).toBeInTheDocument();
  });
});
