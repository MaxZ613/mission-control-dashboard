import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { createQueryClient } from "@/api/DataProvider";
import type { PrivacyLevel } from "../privacy";
import type { WidgetSettingsSpec } from "../types";
import { SettingsForm } from "./SettingsForm";
import { sameValue } from "./values";

/** A made-up widget that uses every field kind, to show the generic form has no widget-specific code. */
const everything: WidgetSettingsSpec = {
  schema: z.object({
    title: z.string().min(1),
    count: z.number().min(1).max(10),
    unit: z.enum(["c", "f"]),
    compact: z.boolean(),
    tags: z.array(z.string()).min(1),
    place: z.object({ name: z.string(), latitude: z.number(), longitude: z.number() }),
  }),
  fields: [
    { kind: "text", key: "title", label: "Title", maxLength: 20, placeholder: "A title" },
    { kind: "number", key: "count", label: "Count", min: 1, max: 10, step: 1 },
    {
      kind: "select",
      key: "unit",
      label: "Unit",
      options: [
        { value: "c", label: "Celsius" },
        { value: "f", label: "Fahrenheit" },
      ],
    },
    { kind: "toggle", key: "compact", label: "Compact" },
    { kind: "symbolList", key: "tags", label: "Tags", max: 3 },
    { kind: "location", key: "place", label: "Place" },
  ],
};
const initial = {
  title: "Hello",
  count: 3,
  unit: "c",
  compact: false,
  tags: ["AA", "BB"],
  place: { name: "Secret Town", latitude: 1, longitude: 2 },
};

function setup(
  props: {
    spec?: WidgetSettingsSpec;
    initial?: Record<string, unknown>;
    privacy?: PrivacyLevel;
    pending?: boolean;
    error?: string | null;
  } = {},
) {
  const onSave = vi.fn();
  const onCancel = vi.fn();
  render(
    <QueryClientProvider client={createQueryClient()}>
      <SettingsForm
        spec={props.spec ?? everything}
        initial={props.initial ?? initial}
        privacy={props.privacy ?? "off"}
        pending={props.pending ?? false}
        error={props.error ?? null}
        onSave={onSave}
        onCancel={onCancel}
      />
    </QueryClientProvider>,
  );
  return { onSave, onCancel };
}

const save = () => screen.getByRole("button", { name: /^Sav/ });

describe("the generic settings form renders each field kind from a spec", () => {
  it("draws a labelled control for every field, with the initial values", () => {
    setup();
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Hello");
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveAttribute("maxlength", "20");
    expect(screen.getByRole("spinbutton", { name: "Count" })).toHaveValue(3);
    expect(screen.getByRole("combobox", { name: "Unit" })).toHaveValue("c");
    expect(screen.getByRole("switch", { name: "Compact" })).not.toBeChecked();
    expect(within(screen.getByRole("list", { name: "Tags" })).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByRole("combobox", { name: "Place" })).toBeInTheDocument();
    expect(screen.getByText("Secret Town")).toBeInTheDocument();
  });

  it("Save is disabled until something changes, and Cancel calls onCancel without saving", async () => {
    const { onSave, onCancel } = setup();
    expect(save()).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("a text change enables Save, and Save hands over the whole draft", async () => {
    const user = userEvent.setup();
    const { onSave } = setup();
    await user.type(screen.getByRole("textbox", { name: "Title" }), "!");
    await user.click(save());
    expect(onSave).toHaveBeenCalledWith({ ...initial, title: "Hello!" });
  });

  it("changing a value back to the saved one disables Save again", async () => {
    const user = userEvent.setup();
    setup();
    await user.type(screen.getByRole("textbox", { name: "Title" }), "!");
    expect(save()).toBeEnabled();
    await user.type(screen.getByRole("textbox", { name: "Title" }), "{Backspace}");
    expect(save()).toBeDisabled();
  });

  it("the number field passes numbers on, and an empty box is invalid (Save disabled)", async () => {
    const user = userEvent.setup();
    const { onSave } = setup();
    const count = screen.getByRole("spinbutton", { name: "Count" });
    await user.clear(count);
    expect(save()).toBeDisabled(); // undefined fails the schema
    await user.type(count, "7");
    await user.click(save());
    expect(onSave).toHaveBeenCalledWith({ ...initial, count: 7 });
  });

  it("a number over the schema's maximum is invalid", async () => {
    const user = userEvent.setup();
    setup();
    const count = screen.getByRole("spinbutton", { name: "Count" });
    await user.clear(count);
    await user.type(count, "11");
    expect(save()).toBeDisabled();
  });

  it("the select field lists its options, changes the value, and shows 'Choose…' for a value it does not offer", async () => {
    const user = userEvent.setup();
    const { onSave } = setup();
    const unit = screen.getByRole("combobox", { name: "Unit" });
    expect(
      within(unit)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Celsius", "Fahrenheit"]);
    await user.selectOptions(unit, "f");
    expect(unit).toHaveValue("f");
    await user.click(save());
    expect(onSave).toHaveBeenCalledWith({ ...initial, unit: "f" });
  });

  it("a select whose saved value is not among the options shows a placeholder choice", () => {
    setup({ initial: { ...initial, unit: "kelvin" } });
    expect(
      within(screen.getByRole("combobox", { name: "Unit" })).getAllByRole("option")[0],
    ).toHaveTextContent("Choose…");
  });

  it("the toggle field flips with a click or Space and saves true", async () => {
    const user = userEvent.setup();
    const { onSave } = setup();
    const toggle = screen.getByRole("switch", { name: "Compact" });
    await user.click(toggle);
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(toggle).not.toBeChecked();
    toggle.focus();
    await user.keyboard(" ");
    expect(toggle).toBeChecked();
    await user.click(save());
    expect(onSave).toHaveBeenCalledWith({ ...initial, compact: true });
  });

  it("Enter in the text box submits a valid, changed draft; an unchanged one does nothing", async () => {
    const user = userEvent.setup();
    const { onSave } = setup();
    const title = screen.getByRole("textbox", { name: "Title" });
    await user.click(title);
    await user.keyboard("{Enter}");
    expect(onSave).not.toHaveBeenCalled();
    await user.type(title, "?{Enter}");
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("while a save is pending Save says Saving… and both buttons are disabled", () => {
    setup({ pending: true });
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  it("a server error is shown inline as an alert", () => {
    setup({ error: "The settings were refused (invalid symbols)." });
    expect(screen.getByRole("alert")).toHaveTextContent("The settings were refused (invalid symbols).");
  });

  it("works for a spec with one field and nothing else (a new widget only declares fields)", async () => {
    const user = userEvent.setup();
    const { onSave } = setup({
      spec: {
        schema: z.object({ on: z.boolean() }),
        fields: [{ kind: "toggle", key: "on", label: "Switch" }],
      },
      initial: { on: false },
    });
    await user.click(screen.getByRole("switch", { name: "Switch" }));
    await user.click(save());
    expect(onSave).toHaveBeenCalledWith({ on: true });
  });
});

describe("the settings form: privacy", () => {
  it.each<PrivacyLevel>(["semi", "full"])(
    "at %s the current values are hidden until Show values is pressed",
    async (level) => {
      const user = userEvent.setup();
      setup({ privacy: level });
      expect(screen.queryByText("Secret Town")).not.toBeInTheDocument();
      expect(screen.queryByText("AA")).not.toBeInTheDocument();
      expect(screen.getByText("Current values are hidden.")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Remove item 1" })).toBeInTheDocument(); // not "Remove AA"
      await user.click(screen.getByRole("button", { name: "Show values" }));
      expect(screen.getByText("Secret Town")).toBeInTheDocument();
      expect(screen.getByText("AA")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Remove AA" })).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Hide values" }));
      expect(screen.queryByText("Secret Town")).not.toBeInTheDocument();
    },
  );

  it("at off there is no Show button and the values show", () => {
    setup({ privacy: "off" });
    expect(screen.queryByRole("button", { name: /values$/ })).not.toBeInTheDocument();
    expect(screen.getByText("Secret Town")).toBeInTheDocument();
  });

  it("non-private fields (text, number, select) are not masked", () => {
    setup({ privacy: "full" });
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Hello");
  });
});

describe("sameValue", () => {
  it.each([
    [1, 1, true],
    [1, 2, false],
    [[1, 2], [1, 2], true],
    [[1, 2], [2, 1], false],
    [[1], [1, 2], false],
    [{ a: 1, b: [1] }, { b: [1], a: 1 }, true],
    [{ a: 1 }, { a: 1, b: undefined }, true],
    [{ a: 1 }, { a: 1, b: 2 }, false],
    [{ a: 1 }, [1], false],
    [[], {}, false],
    [null, {}, false],
    ["a", "a", true],
  ])("%j and %j: %s", (a, b, same) => {
    expect(sameValue(a, b)).toBe(same);
  });
});
