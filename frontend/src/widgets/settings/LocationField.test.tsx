import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/api/DataProvider";
import type { GeocodePlace } from "@/api/schemas";
import { takeConsoleCalls } from "@/test/console-guard";
import { server } from "@/test/server";
import { PrivacyProvider, type PrivacyLevel } from "../privacy";
import type { FieldSpec } from "../types";
import { LocationField, placeLabel, SEARCH_DEBOUNCE_MS } from "./fields/LocationField";

const BASE = "http://127.0.0.1:8000";
const spec: Extract<FieldSpec, { kind: "location" }> = {
  kind: "location",
  key: "location",
  label: "Location",
};

const PARIS: GeocodePlace = {
  name: "Paris",
  admin1: "Île-de-France",
  country: "France",
  latitude: 48.85,
  longitude: 2.35,
};
const PARISVILLE: GeocodePlace = {
  name: "Parisville",
  admin1: "Quebec",
  country: "Canada",
  latitude: 46.2,
  longitude: -71.8,
};
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };

function answer(places: GeocodePlace[]): string[] {
  const asked: string[] = [];
  server.use(
    http.get(`${BASE}/api/geocode`, ({ request }) => {
      asked.push(new URL(request.url).searchParams.get("q") ?? "");
      return HttpResponse.json(places);
    }),
  );
  return asked;
}

function Harness({ level = "off", masked = false }: { level?: PrivacyLevel; masked?: boolean }) {
  const [value, setValue] = useState<unknown>(BOSTON);
  return (
    <QueryClientProvider client={createQueryClient()}>
      <PrivacyProvider level={level}>
        <LocationField spec={spec} value={value} masked={masked} onChange={setValue} />
        <output aria-label="picked">{JSON.stringify(value)}</output>
      </PrivacyProvider>
    </QueryClientProvider>
  );
}

const box = () => screen.getByRole("combobox", { name: "Location" });
const picked = () =>
  JSON.parse(screen.getByRole("status", { name: "picked" }).textContent) as Record<string, unknown>;

afterEach(() => {
  vi.useRealTimers();
});

/** Real timers (the debounce is 300 ms): fine for most tests; the debounce tests below use fake ones. */
describe("location field: the search", () => {
  it("shows the current location above the box", () => {
    render(<Harness />);
    expect(screen.getByText(/Current location:/)).toBeInTheDocument();
    expect(screen.getByText("Boston, MA")).toBeInTheDocument();
    expect(box()).toHaveAttribute("aria-autocomplete", "list");
    expect(box()).toHaveAttribute("aria-expanded", "false");
  });

  it("waits 300 ms after the last key, and only then asks (fake timers)", async () => {
    const asked = answer([PARIS]);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    render(<Harness />);
    fireEvent.change(box(), { target: { value: "pa" } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS - 1);
    });
    expect(asked).toEqual([]);
    fireEvent.change(box(), { target: { value: "par" } }); // a new key restarts the wait
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS - 1);
    });
    expect(asked).toEqual([]);
    expect(screen.getByText("Searching…")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    await vi.waitFor(() => {
      expect(asked).toEqual(["par"]); // one call, for the last text
    });
  });

  it("does not ask for fewer than two characters", async () => {
    const asked = answer([PARIS]);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    render(<Harness />);
    fireEvent.change(box(), { target: { value: " a " } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS * 3);
    });
    expect(asked).toEqual([]);
    expect(screen.queryByText("Searching…")).not.toBeInTheDocument();
  });

  it("asks with the trimmed, space-collapsed text, encoded", async () => {
    const asked = answer([]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "  são   paulo & co ");
    await waitFor(() => {
      expect(asked).toEqual(["são paulo & co"]);
    });
  });

  it("lists the places as 'City, Region, Country' in a listbox of options", async () => {
    answer([PARIS, PARISVILLE, { name: "Nowhere", admin1: null, country: null, latitude: 1, longitude: 2 }]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "pari");
    const options = await screen.findAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual([
      "Paris, Île-de-France, France",
      "Parisville, Quebec, Canada",
      "Nowhere",
    ]);
    expect(screen.getByRole("listbox", { name: "Location results" })).toBeInTheDocument();
    expect(box()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("3 places found. Use the arrow keys.")).toBeInTheDocument();
  });

  it("ArrowDown / ArrowUp move through the options (wrapping) and Enter picks the active one", async () => {
    answer([PARIS, PARISVILLE]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "pari");
    await screen.findAllByRole("option");
    await user.keyboard("{ArrowDown}");
    const [first, second] = screen.getAllByRole("option");
    expect(first).toHaveAttribute("aria-selected", "true");
    expect(box()).toHaveAttribute("aria-activedescendant", first?.id);
    await user.keyboard("{ArrowDown}");
    expect(second).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowDown}"); // past the last: back to the first
    expect(first).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowUp}"); // up from the first: the last
    expect(second).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(picked()).toEqual({
      name: "Parisville, Quebec, Canada",
      latitude: 46.2,
      longitude: -71.8,
      station: null,
    });
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(box()).toHaveValue("");
    expect(screen.getByText("Parisville, Quebec, Canada")).toBeInTheDocument(); // the current location is the pick
  });

  it("ArrowUp from the box opens on the last option; Enter with nothing active picks nothing", async () => {
    answer([PARIS, PARISVILLE]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "pari");
    await screen.findAllByRole("option");
    await user.keyboard("{Enter}");
    expect(picked()["name"]).toBe("Boston, MA");
    await user.keyboard("{ArrowUp}");
    expect(screen.getAllByRole("option")[1]).toHaveAttribute("aria-selected", "true");
  });

  it("a click on an option picks it", async () => {
    answer([PARIS]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "pari");
    await user.click(await screen.findByRole("option", { name: /Paris/ }));
    expect(picked()).toMatchObject({
      name: "Paris, Île-de-France, France",
      latitude: 48.85,
      longitude: 2.35,
    });
  });

  it("Esc closes the list and does not leave the field; with the list shut, Esc bubbles on to the dialog", async () => {
    answer([PARIS]);
    const outer = vi.fn();
    const user = userEvent.setup();
    render(
      // eslint-disable-next-line jsx-a11y/no-static-element-interactions -- stands in for the dialog's Esc listener
      <div
        onKeyDown={(event) => {
          if (event.key === "Escape") outer();
        }}
      >
        <Harness />
      </div>,
    );
    await user.type(box(), "pari");
    await screen.findByRole("option");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("option")).not.toBeInTheDocument();
    expect(box()).toHaveAttribute("aria-expanded", "false");
    expect(outer).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(outer).toHaveBeenCalledTimes(1);
    await user.type(box(), "s"); // typing opens the list again
    expect(await screen.findByRole("option")).toBeInTheDocument();
  });

  it("says when nothing is found", async () => {
    answer([]);
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "zzzzzz");
    expect(await screen.findByText("No places found.")).toBeInTheDocument();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it.each([
    [503, "Place search is unavailable right now."],
    [500, "Couldn't search for places."],
  ])("a %d from the search is reported without a crash", async (status, text) => {
    server.use(
      http.get(`${BASE}/api/geocode`, () =>
        HttpResponse.json({ detail: { message: "x", error: null } }, { status }),
      ),
    );
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "paris");
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(picked()["name"]).toBe("Boston, MA");
  });

  it("a body that is not a list of places is 'Couldn't search' and is reported once in development only", async () => {
    server.use(http.get(`${BASE}/api/geocode`, () => HttpResponse.json({ nope: true })));
    const user = userEvent.setup();
    render(<Harness />);
    await user.type(box(), "paris");
    expect(await screen.findByText("Couldn't search for places.")).toBeInTheDocument();
    takeConsoleCalls(); // the client's development warning about the body
  });

  it("truncates a very long place name to the 80 characters the backend accepts", () => {
    const long: GeocodePlace = {
      name: "N".repeat(60),
      admin1: "A".repeat(30),
      country: "C".repeat(30),
      latitude: 0,
      longitude: 0,
    };
    expect(placeLabel(long)).toHaveLength(80);
    expect(placeLabel(PARIS)).toBe("Paris, Île-de-France, France");
    expect(placeLabel({ ...PARIS, admin1: "", country: null })).toBe("Paris");
  });
});

describe("location field: privacy", () => {
  it("masks the current location (the name is absent from the page) and keeps the search box usable", async () => {
    render(<Harness level="semi" masked />);
    const current = screen.getByText(/Current location:/).parentElement;
    expect(current?.textContent).toBe("Current location: ");
    expect(current?.innerHTML).not.toContain("Boston");
    expect(screen.getByRole("img", { name: "hidden" })).toBeInTheDocument();
    answer([PARIS]);
    const user = userEvent.setup();
    await user.type(box(), "pari");
    expect(await screen.findByRole("option", { name: /Paris/ })).toBeInTheDocument(); // results are what the user asked for
  });
});
