import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SettingsTab } from "./settingsLink";
import { SETTINGS_KEY, useSettings } from "@/settings";
import { server } from "@/test/server";
import { SETTINGS_TAB_KEY, SettingsView } from "./SettingsView";
import { BASE, healthBody, mockApi, renderApp, resetStores } from "./test-utils";

beforeEach(() => {
  resetStores();
  mockApi();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Settings: tabs (s4-ui)", () => {
  const tab = (name: string) => screen.getByRole("tab", { name });
  const TABS = ["General", "Data sources", "Agents", "Notifications", "Launch & approvals"];

  it("is a vertical tab list of five groups, General first; each tab controls its panel", () => {
    renderApp(<SettingsView />);
    const list = screen.getByRole("tablist", { name: "Settings sections" });
    expect(list).toHaveAttribute("aria-orientation", "vertical");
    expect(
      within(list)
        .getAllByRole("tab")
        .map((t) => t.textContent),
    ).toEqual(TABS);
    expect(tab("General")).toHaveAttribute("aria-selected", "true");
    for (const name of TABS) {
      const panelId = tab(name).getAttribute("aria-controls") ?? "";
      const panel = document.getElementById(panelId);
      expect(panel).toHaveAttribute("role", "tabpanel");
      expect(panel).toHaveAttribute("aria-labelledby", tab(name).id);
    }
    // General holds Appearance and Privacy and startup; the others' panels are hidden, never unmounted
    const general = screen.getByRole("tabpanel", { name: "General" });
    expect(within(general).getByRole("region", { name: "Appearance" })).toBeInTheDocument();
    expect(within(general).getByRole("region", { name: "Privacy and startup" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Data sources" })).not.toBeInTheDocument();
    const sources = document.getElementById(tab("Data sources").getAttribute("aria-controls") ?? "");
    expect(sources).not.toBeVisible();
    expect(sources).toHaveAttribute("hidden");
  });

  it("one tab stop; the arrow keys, Home and End move and choose, wrapping at the ends", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    expect(screen.getAllByRole("tab").filter((t) => t.tabIndex === 0)).toEqual([tab("General")]);
    await user.click(tab("General"));
    await user.keyboard("{ArrowDown}");
    expect(tab("Data sources")).toHaveFocus();
    expect(tab("Data sources")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("region", { name: "Data sources" })).toBeVisible();
    expect(screen.getAllByRole("tab").filter((t) => t.tabIndex === 0)).toEqual([tab("Data sources")]);
    await user.keyboard("{End}");
    expect(tab("Launch & approvals")).toHaveFocus();
    expect(screen.getByRole("region", { name: "Security" })).toBeVisible();
    expect(screen.getByRole("region", { name: /^Launch$/ })).toBeVisible();
    await user.keyboard("{ArrowDown}");
    expect(tab("General")).toHaveFocus();
    await user.keyboard("{ArrowUp}");
    expect(tab("Launch & approvals")).toHaveFocus();
    await user.keyboard("{Home}");
    expect(tab("General")).toHaveFocus();
    await user.keyboard("{Shift>}{ArrowDown}{/Shift}"); // a modifier: not a move
    expect(tab("General")).toHaveFocus();
    // Tab leaves the list for the panel's first control
    await user.tab();
    expect(screen.getByRole("radio", { name: "Dark" })).toHaveFocus();
  });

  it("a hidden Launch tab never loads the key's state nor polls the launches; it loads them once shown (b9b F5)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const hits: string[] = [];
    const listen = ({ request }: { request: Request }) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/agents/presence" || path === "/api/agents/launches") hits.push(path);
    };
    server.events.on("request:start", listen);
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime.bind(vi) });
      renderApp(<SettingsView />);
      await vi.advanceTimersByTimeAsync(16_000); // three poll periods while General is shown
      expect(hits.filter((p) => p.endsWith("/presence"))).toEqual([]);
      expect(hits.filter((p) => p.endsWith("/launches")).length).toBeLessThanOrEqual(1);
      await user.click(tab("Launch & approvals"));
      await vi.waitFor(() => {
        expect(hits.filter((p) => p.endsWith("/presence")).length).toBeGreaterThan(0);
      });
      await vi.advanceTimersByTimeAsync(500);
      const loads = hits.filter((p) => p.endsWith("/presence")).length; // the read (and the demo signer's own status read)
      const before = hits.filter((p) => p.endsWith("/launches")).length;
      // shown: it polls. Step the clock until a new read starts (under load a read still in flight is joined by the next
      // poll tick instead of starting another, so one fixed 11 s jump could see no new request).
      await vi.waitFor(
        async () => {
          await vi.advanceTimersByTimeAsync(1_000);
          expect(hits.filter((p) => p.endsWith("/launches")).length).toBeGreaterThan(before);
        },
        { timeout: 10_000, interval: 50 },
      );
      await user.click(tab("General"));
      await vi.advanceTimersByTimeAsync(11_000);
      expect(hits.filter((p) => p.endsWith("/presence")).length).toBe(loads); // loaded once, kept
    } finally {
      server.events.removeListener("request:start", listen);
      vi.useRealTimers();
    }
  });

  it("each group is where it belongs: Agents data, Notifications, and Security with Launch", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    await user.click(tab("Agents"));
    expect(screen.getByRole("tabpanel", { name: "Agents" })).toHaveTextContent("Agents data");
    await user.click(tab("Notifications"));
    expect(
      within(screen.getByRole("tabpanel", { name: "Notifications" })).getByRole("region", {
        name: "Notifications",
      }),
    ).toBeVisible();
  });

  it("the last tab used is remembered per viewer and reopens; a planted value is ignored", async () => {
    const user = userEvent.setup();
    const first = renderApp(<SettingsView />);
    await user.click(tab("Notifications"));
    expect(window.localStorage.getItem(SETTINGS_TAB_KEY)).toBe('"notifications"');
    first.unmount();
    const second = renderApp(<SettingsView />);
    expect(tab("Notifications")).toHaveAttribute("aria-selected", "true");
    second.unmount();
    window.localStorage.setItem(SETTINGS_TAB_KEY, '"<img>"');
    renderApp(<SettingsView />);
    expect(tab("General")).toHaveAttribute("aria-selected", "true");
  });

  it("blocked storage still opens on General and keeps the choice for the session", async () => {
    const user = userEvent.setup();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const first = renderApp(<SettingsView />);
    await user.click(tab("Agents"));
    first.unmount();
    renderApp(<SettingsView />);
    expect(tab("Agents")).toHaveAttribute("aria-selected", "true");
    vi.restoreAllMocks();
  });

  it("a deep link opens its tab, focuses it, and becomes the last used", () => {
    renderApp(<SettingsView tab="launch" />);
    expect(tab("Launch & approvals")).toHaveAttribute("aria-selected", "true");
    expect(tab("Launch & approvals")).toHaveFocus();
    expect(window.localStorage.getItem(SETTINGS_TAB_KEY)).toBe('"launch"');
  });

  it("a new deep link while Settings is open switches to it; none keeps the tab in use", async () => {
    const user = userEvent.setup();
    function Linked() {
      const [linked, setLinked] = useState<SettingsTab | undefined>(undefined);
      return (
        <>
          <button
            type="button"
            onClick={() => {
              setLinked("notifications");
            }}
          >
            link
          </button>
          <button
            type="button"
            onClick={() => {
              setLinked(undefined);
            }}
          >
            plain
          </button>
          <SettingsView tab={linked} />
        </>
      );
    }
    renderApp(<Linked />);
    expect(tab("General")).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("button", { name: "link" }));
    expect(tab("Notifications")).toHaveAttribute("aria-selected", "true");
    expect(tab("Notifications")).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "plain" }));
    expect(tab("Notifications")).toHaveAttribute("aria-selected", "true");
  });

  it("what was typed in a panel survives a switch to another tab and back (panels stay mounted)", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView tab="sources" />);
    const panel = screen.getByRole("tabpanel", { name: "Data sources" });
    panel.dataset["marker"] = "kept"; // the same element after two switches: never remounted
    await user.click(tab("General"));
    await user.click(tab("Data sources"));
    expect(screen.getByRole("tabpanel", { name: "Data sources" }).dataset["marker"]).toBe("kept");
  });

  it("below 768 px the tabs are a dropdown above the panel, and it switches the panel", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(max-width: 767px)",
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }));
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
    const pick = screen.getByRole("combobox", { name: "Section" });
    expect(
      within(pick)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(TABS);
    expect(screen.getByRole("group", { name: "General" })).toBeVisible();
    await user.selectOptions(pick, "launch"); // (by value: the label's & is &amp; in the option's HTML)
    expect(screen.getByRole("region", { name: "Security" })).toBeVisible();
    expect(screen.queryByRole("group", { name: "General" })).not.toBeInTheDocument(); // hidden
    expect(window.localStorage.getItem(SETTINGS_TAB_KEY)).toBe('"launch"');
  });

  it("below 768 px a deep link focuses the Section dropdown (review R2: never <body>)", () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(max-width: 767px)",
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }));
    renderApp(<SettingsView tab="notifications" />);
    const pick = screen.getByRole("combobox", { name: "Section" });
    expect(pick).toHaveFocus();
    expect(pick).toHaveValue("notifications");
  });
});

const root = () => document.documentElement;
const stored = () =>
  (JSON.parse(window.localStorage.getItem(SETTINGS_KEY) ?? "{}") as { state?: Record<string, unknown> })
    .state;

describe("Settings: appearance", () => {
  it("theme: Dark, Light and System change the store and data-theme, and persist", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    const group = screen.getByRole("radiogroup", { name: "Theme" });
    expect(within(group).getByRole("radio", { name: "Dark" })).toBeChecked();
    await user.click(within(group).getByRole("radio", { name: "Light" }));
    expect(useSettings.getState().theme).toBe("light");
    expect(root().dataset["theme"]).toBe("light");
    expect(stored()?.["theme"]).toBe("light");
    await user.click(within(group).getByRole("radio", { name: "System" }));
    expect(useSettings.getState().theme).toBe("system");
    expect(root().dataset["theme"]).toBe("dark"); // jsdom has no light preference
  });

  it("accent: choosing a swatch sets data-accent, and the arrow keys choose too", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    const group = screen.getByRole("radiogroup", { name: "Accent" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(["Cyan", "Violet", "Emerald", "Amber"]);
    await user.click(within(group).getByRole("radio", { name: "Violet" }));
    expect(root().dataset["accent"]).toBe("violet");
    expect(useSettings.getState().accent).toBe("violet");
    await user.keyboard("{ArrowRight}");
    expect(root().dataset["accent"]).toBe("emerald");
    expect(stored()?.["accent"]).toBe("emerald");
  });

  it("density: Compact sets data-density", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    await user.click(screen.getByRole("radio", { name: "Compact" }));
    expect(root().dataset["density"]).toBe("compact");
    expect(useSettings.getState().density).toBe("compact");
    await user.click(screen.getByRole("radio", { name: "Comfortable" }));
    expect(root().dataset["density"]).toBe("comfortable");
  });

  it("theme and density segments are chosen by the arrow keys (F2-1)", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    await user.click(screen.getByRole("radio", { name: "Dark" }));
    await user.keyboard("{ArrowRight}");
    expect(useSettings.getState().theme).toBe("light");
    expect(screen.getByRole("radio", { name: "Light" })).toHaveFocus();
  });
});

describe("Settings: privacy and startup", () => {
  it("privacy at launch is stored, and does not change the level in force now", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    const group = screen.getByRole("radiogroup", { name: "Privacy at launch" });
    expect(within(group).getByRole("radio", { name: "Off" })).toBeChecked();
    await user.click(within(group).getByRole("radio", { name: "Semi" }));
    expect(useSettings.getState().privacyAtLaunch).toBe("semi");
    expect(useSettings.getState().privacy).toBe("off");
    expect(stored()?.["privacyAtLaunch"]).toBe("semi");
    expect(stored()).not.toHaveProperty("privacy");
    await user.click(within(group).getByRole("radio", { name: "Full" }));
    expect(useSettings.getState().privacyAtLaunch).toBe("full");
  });

  it("clicking the word 'Animations' flips the switch (the text is its label), and the note describes it", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    const toggle = screen.getByRole("switch", { name: "Animations" });
    expect(toggle).toHaveAccessibleDescription(/Numbers glide/);
    await user.click(screen.getByText("Animations", { selector: "label" }));
    expect(toggle).not.toBeChecked();
    expect(useSettings.getState().animateNumbers).toBe(false);
  });

  it("'Animations' is a switch, on by default", async () => {
    const user = userEvent.setup();
    renderApp(<SettingsView />);
    const toggle = screen.getByRole("switch", { name: "Animations" });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(useSettings.getState().animateNumbers).toBe(false);
    expect(stored()?.["animateNumbers"]).toBe(false);
  });
});

describe("Settings: data sources", () => {
  const sources = () => within(screen.getByRole("region", { name: "Data sources" }));

  it("lists the six sources with detail and interval, read-only, and no per-source switches", async () => {
    renderApp(<SettingsView tab="sources" />);
    const rows = sources().getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringMatching(/^WeatherOpen-Meteo \/ KBOS60 s/),
      expect.stringMatching(/^FinanceVOO, SCHD60 s/),
      expect.stringMatching(/^Hacker Newstop 5 stories60 s/),
      expect.stringMatching(/^World newsBBC World15 min/),
      expect.stringMatching(/^SystemCPU, memory, disk, network1 s/),
      expect.stringMatching(/^Git and projectsapproved projects, GitHub CLI30 s/), // wi-c
    ]);
    expect(sources().queryByRole("switch")).not.toBeInTheDocument();
    expect(await sources().findAllByText("Live")).not.toHaveLength(0);
  });

  it("shows each source's status from /api/health: Waiting, Live, Stale and Unavailable", async () => {
    const body = structuredClone(healthBody("ok")) as { caches: Record<string, Record<string, unknown>> };
    body.caches["weather"] = { ...body.caches["weather"], stale: true, error: "timeout" };
    body.caches["news"] = { has_data: false, fetched_at: null, stale: false, error: "feed down" };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    renderApp(<SettingsView tab="sources" />);
    expect(sources().getAllByText("Waiting")).toHaveLength(6); // before the first answer (wi-c: the git source too)
    expect(await sources().findByText("Stale")).toBeInTheDocument();
    expect(sources().getByText("Unavailable")).toBeInTheDocument();
    expect(sources().getAllByText("Live")).toHaveLength(3);
  });
});
