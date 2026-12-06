import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { useSettings } from "@/settings";
import { loadCapture } from "@/api/__fixtures__/load";
import type { System } from "@/api/schemas";
import { bytesRate } from "@/lib/format";
import { renderWithData } from "@/test/render";
import { Panel } from "../Panel";
import { PANEL_MATRIX, renderWidget } from "../test-utils";
import def from "./index";

const body = loadCapture("ok").routes["/api/system"]?.body as unknown as System;
const GB = 1024 ** 3;
const MB = 1024 ** 2;

const withData = (patch: Partial<System>): System => ({ ...body, ...patch });

describe("system widget: states × privacy", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "demo: source unavailable" : undefined },
      privacy,
    );
    expect(screen.getByRole("heading", { name: "System" })).toBeInTheDocument();
    if (state === "loading") {
      expect(screen.getByText("Loading")).toBeInTheDocument();
      expect(screen.queryByRole("img", { name: /percent/ })).not.toBeInTheDocument();
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      expect(screen.queryByRole("img", { name: /percent/ })).not.toBeInTheDocument();
      return;
    }
    // The widget has no private data: the same body shows at every level.
    expect(screen.getByRole("img", { name: "CPU 35 percent" })).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "hidden" })).not.toBeInTheDocument();
    expect(screen.getByText("58 s ago")).toBeInTheDocument();
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    else expect(screen.queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
  });
});

describe("system widget: values", () => {
  it("uses the fast (200 ms) glide for its every-second numbers: rings and bars sweep with it", () => {
    renderWidget(def, { state: "ok", data: body });
    for (const name of ["CPU 35 percent", "Memory 71 percent", "Disk 88 percent"])
      expect(screen.getByRole("img", { name }).getAttribute("style")).toContain("--sweep-ms: 200ms");
    for (const name of ["Network", "Disk I/O"])
      expect(screen.getByRole("progressbar", { name }).getAttribute("style")).toContain("--sweep-ms: 200ms");
  });

  it("labels the three rings with their rounded percentages", () => {
    renderWidget(def, { state: "ok", data: body });
    expect(screen.getByRole("img", { name: "CPU 35 percent" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Memory 71 percent" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Disk 88 percent" })).toBeInTheDocument();
  });

  it("shows the ring percentages as text too, in a mono face", () => {
    renderWidget(def, { state: "ok", data: withData({ cpu_pct: 12.4 }) });
    const ring = screen.getByRole("img", { name: "CPU 12 percent" });
    expect(ring).toHaveTextContent("12%");
  });

  it("shows network and disk I/O totals with bytesRate and sets the bars on V1's scales", () => {
    const data = withData({
      net: { recv_bps: 12.5 * MB, sent_bps: 0 },
      disk_io: { read_bps: 25 * MB, write_bps: 25 * MB },
    });
    renderWidget(def, { state: "ok", data });
    expect(screen.getByText(bytesRate(12.5 * MB))).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Network" })).toHaveAttribute("aria-valuenow", "50");
    expect(screen.getByText(bytesRate(50 * MB))).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Disk I/O" })).toHaveAttribute("aria-valuenow", "50");
  });

  it("clamps the bars at full scale and shows zero rates", () => {
    const data = withData({
      net: { recv_bps: 100 * MB, sent_bps: 100 * MB },
      disk_io: { read_bps: 0, write_bps: 0 },
    });
    renderWidget(def, { state: "ok", data });
    expect(screen.getByRole("progressbar", { name: "Network" })).toHaveAttribute("aria-valuenow", "100");
    expect(screen.getByRole("progressbar", { name: "Disk I/O" })).toHaveAttribute("aria-valuenow", "0");
    expect(screen.getByText("0 B/s")).toBeInTheDocument();
    expect(screen.getByText("200.0 MB/s")).toBeInTheDocument();
  });

  it("handles extreme values: 100 percent, 0 percent and GB/s rates", () => {
    const data = withData({
      cpu_pct: 100,
      ram_pct: 0,
      disk_pct: 99.9,
      net: { recv_bps: 3 * GB, sent_bps: 0 },
    });
    renderWidget(def, { state: "ok", data });
    expect(screen.getByRole("img", { name: "CPU 100 percent" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Memory 0 percent" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Disk 100 percent" })).toBeInTheDocument();
    expect(screen.getByText("3.0 GB/s")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Network" })).toHaveAttribute("aria-valuenow", "100");
  });
});

describe("system widget: tooltips", () => {
  it("the Disk label shows the drive in its tooltip", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: body });
    const disk = screen.getByRole("button", { name: "Disk" });
    for (let i = 0; i < 10 && document.activeElement !== disk; i++) await user.tab(); // Tab reaches it
    expect(disk).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("C:\\");
  });

  it("the network value shows the down / up split", async () => {
    const user = userEvent.setup();
    const data = withData({ net: { recv_bps: 2 * MB, sent_bps: 512 * 1024 } });
    renderWidget(def, { state: "ok", data });
    await user.hover(screen.getByRole("button", { name: "Network 2.5 MB/s" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("↓ 2.0 MB/s · ↑ 512 KB/s");
  });

  it("the disk I/O value shows the read / write split", async () => {
    const user = userEvent.setup();
    const data = withData({ disk_io: { read_bps: 1 * MB, write_bps: 3 * MB } });
    renderWidget(def, { state: "ok", data });
    await user.hover(screen.getByRole("button", { name: "Disk I/O 4.0 MB/s" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("read 1.0 MB/s · write 3.0 MB/s");
  });
});

describe("system widget: live", () => {
  it("has no refresh button, and a streamed update reaches the screen", () => {
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={def} privacy="off" size={{ w: 5, h: 3 }} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("system", { version: 1, available: true, body, error: null });
    });
    expect(screen.getByRole("img", { name: "CPU 35 percent" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Refresh/ })).not.toBeInTheDocument();
    act(() => {
      harness.source.send("system", {
        version: 2,
        available: true,
        body: withData({ cpu_pct: 90 }),
        error: null,
      });
    });
    expect(screen.getByRole("img", { name: "CPU 90 percent" })).toBeInTheDocument();
  });
});

describe("system widget: ring colour follows V1's rule on the rounded number", () => {
  const firstStop = (ring: Element) => ring.querySelector("stop")?.getAttribute("style") ?? "";

  it.each([
    [69.4, "--accent", "69"],
    [69.6, "--amber", "70"],
    [70, "--amber", "70"],
    [84.4, "--amber", "84"],
    [84.6, "--red", "85"],
    [85, "--red", "85"],
    [100, "--red", "100"],
    [0, "--accent", "0"],
  ])("memory at %s percent: colour %s, text %s", (pct, stop, shown) => {
    renderWidget(def, { state: "ok", data: withData({ ram_pct: pct }) });
    const ring = screen.getByRole("img", { name: `Memory ${shown} percent` });
    expect(ring).toHaveTextContent(`${shown}%`);
    expect(firstStop(ring)).toContain(stop);
  });

  it("respects the animate-numbers setting on every ring and bar", () => {
    useSettings.setState({ animateNumbers: false });
    try {
      renderWidget(def, { state: "ok", data: body });
      for (const name of [/^CPU/, /^Memory/, /^Disk \d+/])
        expect(screen.getByRole("img", { name })).toHaveAttribute("data-animate", "false");
      for (const name of ["Network", "Disk I/O"])
        expect(screen.getByRole("progressbar", { name })).toHaveAttribute("data-animate", "false");
    } finally {
      useSettings.setState({ animateNumbers: true });
    }
  });
});
