import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithData } from "@/test/render";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_SETTINGS, SETTINGS_KEY, useSettings } from "@/settings";
import { DEFAULT_SOUND } from "@/settings/schema";
import { fakeAudio, type FakeAudio } from "@/test/fakeAudio";
import {
  BUILD_FOLDER_TEXT,
  DENIED_TEXT,
  NO_SOUND_TEXT,
  NotificationsSettings,
  SENT_TEXT,
} from "./NotificationsSettings";
import { peakGain, setAudioFactory } from "./sound";
import { recordingNotifier, type Notifier, type ToastLog } from "./notifier";
import { usePermission } from "./permission";
import { TEST_BODY, TEST_TITLE } from "./text";

let log: ToastLog;
let notifier: Notifier;

beforeEach(() => {
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  usePermission.setState({ state: null });
  log = { shown: [], click: () => undefined, permission: "granted" };
  notifier = recordingNotifier(log);
});

const main = () => screen.getByRole("switch", { name: "Agent notifications" });
const kind = (name: string) => screen.getByRole("switch", { name });

describe("Settings → Notifications", () => {
  it("is on by default with every kind on, and never asks for the permission just by being shown", async () => {
    const request = vi.spyOn(notifier, "request");
    renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(screen.getByRole("region", { name: "Notifications" })).toBeInTheDocument();
    expect(main()).toBeChecked();
    for (const name of [
      "Needs approval",
      "Needs input",
      "Failed",
      "Finished, your turn",
      "May be stuck",
      "Spending fast",
    ])
      expect(kind(name)).toBeChecked();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    expect(request).not.toHaveBeenCalled();
  });

  it("each switch is saved through the settings store; the kinds are off and disabled while the main switch is off", async () => {
    const user = userEvent.setup();
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await user.click(kind("Needs input"));
    expect(useSettings.getState().notifications).toEqual({ ...DEFAULT_SETTINGS.notifications, input: false });
    await user.click(main());
    expect(useSettings.getState().notifications.enabled).toBe(false);
    for (const name of [
      "Needs approval",
      "Needs input",
      "Failed",
      "Finished, your turn",
      "May be stuck",
      "Spending fast",
    ]) {
      expect(kind(name)).toBeDisabled();
      expect(kind(name)).not.toBeChecked();
    }
    const saved = JSON.parse(window.localStorage.getItem(SETTINGS_KEY) ?? "{}") as {
      state: { notifications: unknown };
    };
    expect(saved.state.notifications).toEqual({
      enabled: false,
      approval: true,
      input: false,
      failed: true,
      finished: true,
      stuck: true,
      cost: true,
      request: true,
      sound: DEFAULT_SOUND,
    });
    await user.click(main());
    expect(kind("Needs input")).not.toBeChecked(); // the kind's own choice comes back with the main switch
    expect(kind("Needs approval")).toBeChecked();
  });

  it("B4: the finished and stuck kinds are their own switches, saved like the others", async () => {
    const user = userEvent.setup();
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await user.click(kind("Finished, your turn"));
    expect(useSettings.getState().notifications).toEqual({
      ...DEFAULT_SETTINGS.notifications,
      finished: false,
    });
    await user.click(kind("May be stuck"));
    expect(useSettings.getState().notifications).toEqual({
      ...DEFAULT_SETTINGS.notifications,
      finished: false,
      stuck: false,
    });
    expect(kind("Needs approval")).toBeChecked(); // the A4 kinds are untouched
    await user.click(kind("Spending fast")); // B7
    expect(useSettings.getState().notifications.cost).toBe(false);
  });

  it("turning notifications on asks for the permission when it is not granted; denied shows a note", async () => {
    const user = userEvent.setup();
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    log.permission = "default";
    const request = vi.spyOn(notifier, "request").mockResolvedValue("denied");
    renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(main());
    expect(request).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("alert")).toHaveTextContent(DENIED_TEXT);
    await user.click(main()); // off: the note goes (nothing would be shown anyway)
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("turning notifications on with the permission already granted asks nothing", async () => {
    const user = userEvent.setup();
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    const request = vi.spyOn(notifier, "request");
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await user.click(main());
    expect(request).not.toHaveBeenCalled();
    expect(useSettings.getState().notifications.enabled).toBe(true);
  });

  it("D9 P-18: the line beside the test button says, labelled, what a notification may show", () => {
    renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(
      screen.getByText("Notifications show at most the project name (and none at semi or full privacy)."),
    ).toBeInTheDocument();
  });

  it("a test notification has fixed text; it asks first when the permission is not granted, and stops if denied", async () => {
    const user = userEvent.setup();
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await user.click(screen.getByRole("button", { name: "Send a test notification" }));
    expect(log.shown).toEqual([{ id: 1, title: TEST_TITLE, body: TEST_BODY }]);
    expect(screen.getByRole("status")).toHaveTextContent(SENT_TEXT);

    usePermission.setState({ state: "default" });
    const request = vi.spyOn(notifier, "request").mockResolvedValue("denied");
    await user.click(screen.getByRole("button", { name: "Send a test notification" }));
    expect(request).toHaveBeenCalledTimes(1);
    expect(log.shown).toHaveLength(1);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(DENIED_TEXT);
  });

  it("HC-app: a copy run from its build folder says its toasts come as PowerShell and can't be clicked open", async () => {
    log.identity = "build-folder";
    const view = renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(await screen.findByText(BUILD_FOLDER_TEXT)).toBeInTheDocument();
    view.unmount();
    log.identity = "app";
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    expect(screen.queryByText(BUILD_FOLDER_TEXT)).not.toBeInTheDocument();
  });
});

describe("5.2 SA: Settings → Notifications, the chime", () => {
  let audio: FakeAudio;
  beforeEach(() => {
    audio = fakeAudio();
    setAudioFactory(audio.factory);
  });
  afterEach(() => {
    setAudioFactory(undefined);
  });
  const needsSwitch = () => screen.getByRole("switch", { name: "Sound when an agent needs you" });
  const turnSwitch = () => screen.getByRole("switch", { name: "Sound when it is your turn" });
  const volume = () => screen.getByRole("slider", { name: "Sound volume" });

  it("needs you is on and your turn off by default, at volume 50; the switches work with notifications off", async () => {
    const user = userEvent.setup();
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(needsSwitch()).toBeChecked();
    expect(needsSwitch()).toBeEnabled();
    expect(turnSwitch()).not.toBeChecked();
    expect(volume()).toHaveValue("50");
    await user.click(turnSwitch());
    await user.click(needsSwitch());
    expect(useSettings.getState().notifications).toEqual({
      ...DEFAULT_SETTINGS.notifications,
      enabled: false,
      sound: { needs: false, turn: true, volume: 50 },
    });
    const saved = JSON.parse(window.localStorage.getItem(SETTINGS_KEY) ?? "{}") as {
      state: { notifications: { sound: unknown } };
    };
    expect(saved.state.notifications.sound).toEqual({ needs: false, turn: true, volume: 50 });
  });

  it("the volume slider is saved, in steps of 10", () => {
    renderWithData(<NotificationsSettings notifier={notifier} />);
    fireEvent.change(volume(), { target: { value: "80" } });
    expect(useSettings.getState().notifications.sound.volume).toBe(80);
    expect(volume()).toHaveAttribute("aria-valuetext", "80%");
    expect(volume()).toHaveAttribute("step", "10");
    expect(useSettings.getState().notifications.approval).toBe(true); // the toast switches untouched
  });

  it("each test button plays its own chime at the current volume, even with its switch off", async () => {
    const user = userEvent.setup();
    useSettings.setState({
      notifications: { ...DEFAULT_SETTINGS.notifications, sound: { needs: false, turn: false, volume: 70 } },
    });
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await user.click(screen.getByRole("button", { name: "Test sound: Sound when an agent needs you" }));
    await user.click(screen.getByRole("button", { name: "Test sound: Sound when it is your turn" }));
    expect(audio.chimes.map((c) => c.map((n) => n.frequency))).toEqual([[659.25, 880], [440]]);
    expect(audio.chimes[0]?.[0]?.peak).toBeCloseTo(peakGain("needs", 70));
    expect(audio.chimes[1]?.[0]?.peak).toBeCloseTo(peakGain("turn", 70));
    expect(log.shown).toEqual([]); // no toast
    expect(screen.queryByText(NO_SOUND_TEXT)).not.toBeInTheDocument();
  });

  it("a test that cannot play says so (volume 0, or no audio)", async () => {
    const user = userEvent.setup();
    useSettings.setState({
      notifications: { ...DEFAULT_SETTINGS.notifications, sound: { ...DEFAULT_SOUND, volume: 0 } },
    });
    renderWithData(<NotificationsSettings notifier={notifier} />);
    await user.click(screen.getByRole("button", { name: "Test sound: Sound when an agent needs you" }));
    // in a live region that was there before the text (so it is announced)
    expect(screen.getByText(NO_SOUND_TEXT)).toHaveAttribute("aria-live", "polite");
    expect(audio.chimes).toEqual([]);
    fireEvent.change(volume(), { target: { value: "40" } });
    expect(screen.queryByText(NO_SOUND_TEXT)).not.toBeInTheDocument(); // a new volume clears it
    await user.click(screen.getByRole("button", { name: "Test sound: Sound when an agent needs you" }));
    expect(screen.queryByText(NO_SOUND_TEXT)).not.toBeInTheDocument();
    expect(audio.chimes).toHaveLength(1);
    setAudioFactory(() => null);
    await user.click(screen.getByRole("button", { name: "Test sound: Sound when it is your turn" }));
    expect(screen.getByText(NO_SOUND_TEXT)).toBeInTheDocument();
  });
});
