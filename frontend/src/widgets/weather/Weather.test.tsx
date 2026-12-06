import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { Weather } from "@/api/schemas";
import { renderWithData } from "@/test/render";
import { Panel } from "../Panel";
import { fetchedAtAgo, PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import { ConditionIcon } from "./ConditionIcon";
import { conditionKind, plainCondition, type ConditionKind } from "./conditions";
import def from "./index";
import { sourceLabel } from "./Weather";

const body = loadCapture("ok").routes["/api/weather"]?.body as unknown as Weather;
const withData = (patch: Partial<Weather>): Weather => ({ ...body, ...patch });

describe("weather widget: states × privacy", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "demo: source unavailable" : undefined },
      privacy,
    );
    expect(screen.getByRole("heading", { name: "Weather" })).toBeInTheDocument();
    if (state === "loading") {
      expect(screen.getByText("Loading")).toBeInTheDocument();
      expect(screen.queryByText(/mph/)).not.toBeInTheDocument();
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      expect(screen.queryByText(/mph/)).not.toBeInTheDocument();
      return;
    }
    expect(screen.getByText("49")).toBeInTheDocument();
    expect(screen.getByText("PARTLY CLOUDY")).toBeInTheDocument();
    expect(screen.queryAllByRole("img", { name: "hidden" })).toHaveLength(privacy === "off" ? 0 : 1); // the station code is personal too
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    else expect(screen.queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
  });
});

describe("weather widget: content", () => {
  it("shows the temperature, condition, wind and the source", () => {
    renderWidget(def, { state: "ok", data: body });
    expect(screen.getByText("49")).toBeInTheDocument();
    expect(screen.getByText("°")).toBeInTheDocument();
    expect(screen.getByText("PARTLY CLOUDY")).toBeInTheDocument();
    expect(screen.getByText("10")).toBeInTheDocument();
    expect(screen.getByText("KBOS")).toBeInTheDocument();
  });

  it("names the Open-Meteo source, and an unknown source as it is sent", () => {
    const { unmount } = renderWidget(def, { state: "ok", data: withData({ source: "OPEN_METEO" }) });
    expect(screen.getByText("Open-Meteo")).toBeInTheDocument();
    unmount();
    renderWidget(def, { state: "ok", data: withData({ source: "OTHER" }) });
    expect(screen.getByText("OTHER")).toBeInTheDocument();
  });

  it("drops the backend's emoji prefix, and has no feels-like value", () => {
    renderWidget(def, { state: "ok", data: withData({ condition_text: "⛅ PARTLY CLOUDY" }) });
    expect(screen.getByText("PARTLY CLOUDY")).toBeInTheDocument();
    expect(screen.queryByText(/feels/i)).not.toBeInTheDocument();
  });

  it("handles extreme and negative values, rounded to whole numbers", () => {
    renderWidget(def, { state: "ok", data: withData({ temperature: -12.6, windspeed: 0 }) });
    expect(screen.getByText("−13")).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
  });

  it("an empty condition text shows a fallback and the unknown icon", () => {
    const { container } = renderWidget(def, { state: "ok", data: withData({ condition_text: "" }) });
    expect(screen.getByText("Unknown conditions")).toBeInTheDocument();
    expect(container.querySelector('svg[data-kind="unknown"]')).not.toBeNull();
  });

  it("picks the icon from the WMO code for an Open-Meteo reading", () => {
    const { container } = renderWidget(def, {
      state: "ok",
      data: withData({ source: "OPEN_METEO", weathercode: 95, condition_text: "THUNDERSTORM" }),
    });
    expect(container.querySelector('svg[data-kind="thunder"]')).not.toBeNull();
  });
});

describe("condition mapping", () => {
  // Independent of the table in conditions.ts; the labels are what core/weather.py sends for each code.
  it.each([
    [0, "\u2600\uFE0F CLEAR SKY", "clear"],
    [1, "\u{1F324}\uFE0F MAINLY CLEAR", "partly"],
    [2, "\u26C5 PARTLY CLOUDY", "partly"],
    [3, "\u2601\uFE0F OVERCAST", "cloudy"],
    [45, "\u{1F32B}\uFE0F FOG", "fog"],
    [48, "\u{1F32B}\uFE0F RIME FOG", "fog"],
    [51, "\u{1F326}\uFE0F LIGHT DRIZZLE", "rain"],
    [55, "\u{1F327}\uFE0F DENSE DRIZZLE", "rain"],
    [57, "\u{1F327}\uFE0F DENSE FREEZING DRIZZLE", "rain"],
    [61, "\u{1F327}\uFE0F SLIGHT RAIN", "rain"],
    [65, "\u{1F327}\uFE0F HEAVY RAIN", "rain"],
    [67, "\u{1F327}\uFE0F HEAVY FREEZING RAIN", "rain"],
    [71, "\u{1F328}\uFE0F SLIGHT SNOW FALL", "snow"],
    [75, "\u2744\uFE0F HEAVY SNOW FALL", "snow"],
    [77, "\u2744\uFE0F SNOW GRAINS", "snow"],
    [80, "\u{1F326}\uFE0F SLIGHT RAIN SHOWERS", "rain"],
    [82, "\u26C8\uFE0F VIOLENT RAIN SHOWERS", "rain"],
    [85, "\u{1F328}\uFE0F SLIGHT SNOW SHOWERS", "snow"],
    [86, "\u2744\uFE0F HEAVY SNOW SHOWERS", "snow"],
    [95, "\u26A1 THUNDERSTORM", "thunder"],
    [96, "\u26C8\uFE0F THUNDERSTORM W/ HAIL", "thunder"],
    [99, "\u26C8\uFE0F HEAVY THUNDERSTORM W/ HAIL", "thunder"],
  ] satisfies [number, string, ConditionKind][])(
    "WMO %i (%s) gives %s by code and by text",
    (code, label, kind) => {
      expect(conditionKind(label, code)).toBe(kind);
      expect(conditionKind(label, null)).toBe(kind);
    },
  );

  it.each([
    ["\u26A1 THUNDERSTORM", "thunder"],
    ["\u{1F327}\uFE0F RAIN", "rain"],
    ["\u{1F326}\uFE0F LIGHT RAIN", "rain"],
    ["\u{1F328}\uFE0F SNOW", "snow"],
    ["\u2744\uFE0F HEAVY SNOW", "snow"],
    ["\u{1F32B}\uFE0F MIST", "fog"],
    ["\u26C5 MOSTLY CLOUDY", "cloudy"],
    ["CONDITION UNKNOWN", "unknown"],
    ["CONDITION CODE 1234", "unknown"],
  ] satisfies [string, ConditionKind][])("METAR text %j gives %s", (text, kind) => {
    expect(conditionKind(text, null)).toBe(kind);
  });

  it.each([
    ["CLEAR SKY", "clear"],
    ["MAINLY CLEAR", "partly"],
    ["PARTLY CLOUDY", "partly"],
    ["MOSTLY CLOUDY", "cloudy"],
    ["OVERCAST", "cloudy"],
    ["LIGHT RAIN", "rain"],
    ["HEAVY RAIN", "rain"],
    ["DRIZZLE", "rain"],
    ["SLIGHT RAIN SHOWERS", "rain"],
    ["LIGHT SNOW", "snow"],
    ["HEAVY SNOW", "snow"],
    ["THUNDERSTORM W/ HAIL", "thunder"],
    ["FOG", "fog"],
    ["MIST", "fog"],
    ["sunny", "clear"],
    ["something odd", "unknown"],
    ["", "unknown"],
  ] satisfies [string, ConditionKind][])("METAR text %j maps to %s", (text, kind) => {
    expect(conditionKind(text, null)).toBe(kind);
  });

  it("an unknown WMO code falls back to the text, then to unknown", () => {
    expect(conditionKind("SLIGHT SNOW FALL", 1234)).toBe("snow");
    expect(conditionKind("CONDITION CODE 1234", 1234)).toBe("unknown");
  });

  it("the code wins over the text", () => {
    expect(conditionKind("CLEAR", 63)).toBe("rain");
  });

  it("every kind has an icon", () => {
    const kinds: ConditionKind[] = ["clear", "partly", "cloudy", "rain", "snow", "thunder", "fog", "unknown"];
    for (const kind of kinds) {
      const { container, unmount } = render(<ConditionIcon kind={kind} />);
      expect(container.querySelector(`svg[data-kind="${kind}"]`)).toHaveAttribute("aria-hidden", "true");
      expect(container.querySelectorAll("path, circle").length).toBeGreaterThan(0);
      unmount();
    }
  });

  it("plainCondition strips leading symbols only", () => {
    expect(plainCondition("\u{1F327}\uFE0F HEAVY RAIN")).toBe("HEAVY RAIN");
    expect(plainCondition("  W/ HAIL")).toBe("W/ HAIL");
    expect(plainCondition("\u2600\uFE0F")).toBe("");
  });
});

describe("weather widget: live", () => {
  it("shows a refresh button, and a streamed update reaches the screen", () => {
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={def} privacy="off" size={{ w: 3, h: 3 }} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("weather", { version: 1, available: true, body, error: null });
    });
    expect(screen.getByRole("button", { name: "Refresh Weather" })).toBeInTheDocument();
    expect(screen.getByText("49")).toBeInTheDocument();
    act(() => {
      harness.source.send("weather", {
        version: 2,
        available: true,
        body: withData({ temperature: 61, condition_text: "LIGHT RAIN" }),
        error: null,
      });
    });
    expect(screen.getByText("61")).toBeInTheDocument();
    expect(screen.getByText("LIGHT RAIN")).toBeInTheDocument();
  });
});

describe("weather widget: the location name and the source label", () => {
  const named = withData({ location_name: "Secret Town, Nowhere", fetched_at: fetchedAtAgo(58) });

  it("shows the place name alone in the header (one line: the age is in its tooltip), at privacy off", () => {
    renderWidget(def, { state: "ok", data: named, ageSeconds: 58 }, "off");
    const place = screen.getByText("Secret Town, Nowhere");
    expect(place).toBeInTheDocument();
    expect(place.closest("[title]")).toHaveAttribute("title", "Updated 58 s ago");
    expect(screen.queryByText(/58 s ago/)).not.toBeInTheDocument();
  });

  it("hides the place at full and keeps the age out of the page text (it is only in the tooltip)", () => {
    renderWidget(def, { state: "ok", data: named, ageSeconds: 58 }, "full");
    expect(screen.queryByText(/Secret Town/)).not.toBeInTheDocument();
  });

  it.each(["semi", "full"] as const)(
    "masks the place name at %s: a redaction bar, and the name is nowhere in the page",
    (level) => {
      renderWidget(def, { state: "ok", data: named }, level);
      expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(2); // the place and the station
      expect(privateLeaks(["Secret Town"])).toEqual([]);
    },
  );

  it("has no name text for a payload from before the location setting existed", () => {
    renderWidget(
      def,
      { state: "ok", data: withData({ fetched_at: fetchedAtAgo(58) }), ageSeconds: 58 },
      "off",
    );
    expect(screen.queryByText(/Secret Town/)).not.toBeInTheDocument();
    expect(screen.getByText("58 s ago")).toBeInTheDocument(); // just the age, no separator
  });

  it.each([
    ["KBOS_METAR", "KBOS"],
    ["LFPG_METAR", "LFPG"],
    ["OPEN_METEO", "Open-Meteo"],
    ["SOMETHING_ELSE", "SOMETHING_ELSE"],
    ["TOOLONG_METAR", "TOOLONG_METAR"],
  ])("labels the source %s as %s", (source, label) => {
    expect(sourceLabel(source)).toBe(label);
  });

  it("shows the station code of any METAR station in the footer", () => {
    renderWidget(def, { state: "ok", data: withData({ source: "LFPG_METAR" }) }, "off");
    expect(screen.getByText("LFPG")).toBeInTheDocument();
  });

  it.each(["semi", "full"] as const)(
    "masks the station code at %s (it names the nearest airport)",
    (level) => {
      renderWidget(def, { state: "ok", data: withData({ source: "LFPG_METAR" }) }, level);
      expect(screen.queryByText("LFPG")).not.toBeInTheDocument();
      expect(privateLeaks(["LFPG"])).toEqual([]);
    },
  );

  it("never masks the Open-Meteo label", () => {
    renderWidget(def, { state: "ok", data: withData({ source: "OPEN_METEO" }) }, "full");
    expect(screen.getByText("Open-Meteo")).toBeInTheDocument();
  });
});
