import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { Stepper } from "./Stepper";

/* wi-h1: the stepper as one grouped control with a typed field: typing clamps or reverts on blur / Enter, the keys keep
 * working, the ten-at-a-time steps only for a wide range, aria-disabled bounds, the disabled state, and its names. */

function Harness({
  min = 1,
  max = 110,
  start = 60,
  disabled = false,
  onSubmit,
}: {
  min?: number;
  max?: number;
  start?: number;
  disabled?: boolean;
  onSubmit?: () => void;
}) {
  const [value, setValue] = useState(start);
  const [changes, setChanges] = useState<number[]>([]);
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit?.();
      }}
    >
      <span id="minutes-label">Minutes (1–110)</span>
      <Stepper
        value={value}
        min={min}
        max={max}
        labelId="minutes-label"
        label="Minutes"
        disabled={disabled}
        onChange={(next) => {
          setValue(next);
          setChanges((all) => [...all, next]);
        }}
      />
      <output data-testid="changes">{changes.join(",")}</output>
      <button type="button">elsewhere</button>
    </form>
  );
}

const field = () => screen.getByRole("spinbutton", { name: "Minutes (1–110)" });
const changes = () => screen.getByTestId("changes").textContent;

describe("the stepper", () => {
  it("is a numeric field with the spinbutton's values, named by its label, and buttons named by their action", () => {
    render(<Harness />);
    const input = field();
    expect(input.tagName).toBe("INPUT");
    expect(input).toHaveAttribute("inputmode", "numeric");
    expect(input).toHaveValue("60");
    expect(input).toHaveAttribute("aria-valuenow", "60");
    expect(input).toHaveAttribute("aria-valuemin", "1");
    expect(input).toHaveAttribute("aria-valuemax", "110");
    expect(screen.queryByRole("textbox")).toBeNull(); // the spinbutton role, not a plain text box
    for (const name of ["Minutes: −10", "Minutes: one less", "Minutes: one more", "Minutes: +10"])
      expect(screen.getByRole("button", { name })).toBeEnabled();
  });

  it.each([
    ["inside the range, then Enter", "45{Enter}", "45", "45"],
    ["above the range, then Enter", "500{Enter}", "110", "110"],
    ["below the range, then Enter", "0{Enter}", "1", "1"],
    ["a negative number, then Enter", "-7{Enter}", "1", "1"],
    ["with spaces, then Enter", " 72 {Enter}", "72", "72"],
    ["inside the range, then blur", "33{Tab}", "33", "33"],
    ["with a leading plus, then Enter", "+45{Enter}", "45", "45"],
    ["in full-width digits, then Enter", "４５{Enter}", "45", "45"],
    ["in full-width digits and plus, above the range, then blur", "＋９９９{Tab}", "110", "110"],
    ["with a full-width minus, then Enter", "－３{Enter}", "1", "1"],
    ["above the range, then blur", "999{Tab}", "110", "110"],
  ])("typing a value %s clamps it to the props' bounds", async (_case, keys, shown, changed) => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    await user.type(field(), keys);
    expect(field()).toHaveValue(shown);
    expect(field()).toHaveAttribute("aria-valuenow", shown);
    expect(changes()).toBe(changed);
  });

  it("uses its own props for the bounds, never a fixed range", async () => {
    const user = userEvent.setup();
    render(<Harness min={5} max={300} start={100} />);
    await user.clear(field());
    await user.type(field(), "250{Enter}");
    expect(field()).toHaveValue("250"); // past 110: this stepper's top is 300
    await user.clear(field());
    await user.type(field(), "2{Enter}");
    expect(field()).toHaveValue("5");
  });

  it.each([
    ["letters", "abc"],
    ["empty", ""],
    ["a fraction", "4.5"],
    ["an exponent", "1e3"],
    ["a lone minus", "-"],
    ["digits and letters", "12abc"],
    ["two signs", "+-5"],
  ])("typing %s and leaving the field goes back to the last good value", async (_case, typed) => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    if (typed !== "") await user.type(field(), typed);
    await user.click(screen.getByRole("button", { name: "elsewhere" })); // blur
    expect(field()).toHaveValue("60");
    expect(changes()).toBe(""); // nothing was ever sent
  });

  it("reverts garbage on Enter too, and an unchanged value sends nothing", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    await user.type(field(), "zz{Enter}");
    expect(field()).toHaveValue("60");
    await user.clear(field());
    await user.type(field(), "60{Enter}");
    expect(field()).toHaveValue("60");
    expect(changes()).toBe("");
  });

  it("Enter commits the typed value and never submits the surrounding form", async () => {
    const user = userEvent.setup();
    const submitted = vi.fn();
    render(<Harness onSubmit={submitted} />);
    await user.clear(field());
    await user.type(field(), "20{Enter}");
    await user.keyboard("{Enter}");
    expect(changes()).toBe("20");
    expect(submitted).not.toHaveBeenCalled();
  });

  it("keeps every WAI-ARIA key while the field has focus, never past the bounds", async () => {
    const user = userEvent.setup();
    render(<Harness min={2} max={30} start={3} />);
    await user.click(field());
    await user.keyboard("{End}");
    expect(field()).toHaveValue("30");
    await user.keyboard("{ArrowUp}{PageUp}");
    expect(field()).toHaveValue("30");
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(field()).toHaveValue("28");
    await user.keyboard("{PageDown}");
    expect(field()).toHaveValue("18");
    await user.keyboard("{ArrowUp}{ArrowUp}");
    expect(field()).toHaveValue("20");
    await user.keyboard("{Home}{ArrowDown}{PageDown}");
    expect(field()).toHaveValue("2");
    expect(changes()).toBe("30,29,28,18,19,20,2");
  });

  it("never steps with Left / Right: they move the caret, typing or not", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.click(field());
    await user.keyboard("{ArrowLeft}{ArrowLeft}{ArrowRight}");
    expect(field()).toHaveValue("60");
    expect((field() as HTMLInputElement).selectionStart).toBe(1); // the caret moved instead
    expect(changes()).toBe("");
  });

  it("steps from a typed number with the keys, and Left/Right move the caret while typing", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    await user.type(field(), "40");
    await user.keyboard("{ArrowLeft}{ArrowRight}"); // the caret moves: no step yet
    expect(changes()).toBe("");
    expect(field()).toHaveValue("40");
    await user.keyboard("{ArrowUp}"); // steps from what was typed, not from 60
    expect(field()).toHaveValue("41");
    await user.clear(field());
    await user.type(field(), "500");
    await user.keyboard("{PageDown}"); // the typed number is clamped first: 110 − 10
    expect(field()).toHaveValue("100");
    await user.clear(field());
    await user.type(field(), "x");
    await user.keyboard("{ArrowUp}"); // garbage typed: steps from the last good value
    expect(field()).toHaveValue("101");
    expect(changes()).toBe("41,100,101");
  });

  it("has −10 and +10 for a wide range, clamped to it, and aria-disabled steps at each bound", async () => {
    const user = userEvent.setup();
    render(<Harness start={95} />);
    await user.click(screen.getByRole("button", { name: "Minutes: +10" }));
    expect(field()).toHaveValue("105");
    await user.click(screen.getByRole("button", { name: "Minutes: +10" }));
    expect(field()).toHaveValue("110"); // clamped
    const more = screen.getByRole("button", { name: "Minutes: one more" });
    const ten = screen.getByRole("button", { name: "Minutes: +10" });
    expect(more).toHaveAttribute("aria-disabled", "true");
    expect(ten).toHaveAttribute("aria-disabled", "true");
    await user.click(ten); // does nothing, and keeps the focus
    expect(ten).toHaveFocus();
    expect(screen.getByRole("button", { name: "Minutes: one less" })).not.toHaveAttribute("aria-disabled");
    await user.keyboard("{Shift>}{Tab}{/Shift}{Shift>}{Tab}{/Shift}"); // the aria-disabled + is still in the Tab order
    expect(field()).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Minutes: −10" }));
    await user.click(screen.getByRole("button", { name: "Minutes: one less" }));
    expect(field()).toHaveValue("99");
    await user.keyboard("{Home}");
    expect(field()).toHaveValue("99"); // Home only works in the field: the focus is on "one less", so nothing
  });

  it("marks the bottom bound's steps aria-disabled and leaves them focusable", async () => {
    const user = userEvent.setup();
    render(<Harness start={1} />);
    const less = screen.getByRole("button", { name: "Minutes: one less" });
    const ten = screen.getByRole("button", { name: "Minutes: −10" });
    expect(less).toHaveAttribute("aria-disabled", "true");
    expect(ten).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("button", { name: "Minutes: one more" })).not.toHaveAttribute("aria-disabled");
    await user.click(less);
    expect(less).toHaveFocus();
    await user.click(ten);
    expect(changes()).toBe("");
  });

  it("commits typed text before a button steps from it (blur runs first)", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    await user.type(field(), "50");
    await user.click(screen.getByRole("button", { name: "Minutes: one more" }));
    expect(field()).toHaveValue("51");
    await user.clear(field());
    await user.type(field(), "30");
    await user.click(screen.getByRole("button", { name: "Minutes: −10" }));
    expect(field()).toHaveValue("20");
    expect(changes()).toBe("50,51,30,20");
  });

  it("while typing, reads out the typed text (aria-valuetext) and its clamped number (aria-valuenow)", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    expect(field()).not.toHaveAttribute("aria-valuetext"); // at rest the number speaks for itself
    await user.clear(field());
    await user.type(field(), "45");
    expect(field()).toHaveAttribute("aria-valuetext", "45");
    expect(field()).toHaveAttribute("aria-valuenow", "45");
    await user.type(field(), "0");
    expect(field()).toHaveAttribute("aria-valuetext", "450"); // what is shown
    expect(field()).toHaveAttribute("aria-valuenow", "110"); // 450, clamped
    await user.clear(field());
    await user.type(field(), "x");
    expect(field()).toHaveAttribute("aria-valuetext", "x");
    expect(field()).toHaveAttribute("aria-valuenow", "60");
    expect(changes()).toBe(""); // nothing committed yet
    await user.keyboard("{Enter}");
    expect(field()).not.toHaveAttribute("aria-valuetext"); // back to the value
  });

  it("leaves an input method's composing Enter alone: it confirms the text, it doesn't commit", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.clear(field());
    await user.type(field(), "４５");
    fireEvent.keyDown(field(), { key: "Enter", isComposing: true });
    expect(field()).toHaveValue("４５"); // still the draft
    expect(changes()).toBe("");
    fireEvent.keyDown(field(), { key: "Enter" });
    expect(field()).toHaveValue("45");
    expect(changes()).toBe("45");
  });

  it.each([
    [19, false],
    [20, true],
  ])("a range of %i has ten-at-a-time steps: %s", (span, tens) => {
    render(<Harness min={1} max={1 + span} start={5} />);
    expect(screen.queryByRole("button", { name: "Minutes: +10" }) !== null).toBe(tens);
    expect(screen.queryByRole("button", { name: "Minutes: −10" }) !== null).toBe(tens);
  });

  it("drops an uncommitted draft when the value changes from outside", async () => {
    const user = userEvent.setup();
    const props = { min: 1, max: 110, labelId: "minutes-label", label: "Minutes", onChange: vi.fn() };
    const { rerender } = render(
      <>
        <span id="minutes-label">Minutes (1–110)</span>
        <Stepper value={60} {...props} />
      </>,
    );
    await user.clear(field());
    await user.type(field(), "45");
    rerender(
      <>
        <span id="minutes-label">Minutes (1–110)</span>
        <Stepper value={80} {...props} />
      </>,
    );
    expect(field()).toHaveValue("80");
    expect(field()).toHaveAttribute("aria-valuenow", "80");
    expect(props.onChange).not.toHaveBeenCalled();
  });

  it("has no ten-at-a-time steps for a narrow range", () => {
    render(<Harness min={2} max={9} start={3} />);
    expect(screen.queryByRole("button", { name: "Minutes: +10" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Minutes: −10" })).toBeNull();
    expect(screen.getAllByRole("button", { name: /^Minutes: one (less|more)$/ })).toHaveLength(2);
  });

  it("is inert when disabled: no typing, no keys, no buttons, out of the Tab order", async () => {
    const user = userEvent.setup();
    render(<Harness disabled />);
    const input = field();
    expect(input).toBeDisabled();
    expect(input).toHaveAttribute("aria-disabled", "true");
    expect(input).toHaveAttribute("tabindex", "-1");
    for (const button of screen.getAllByRole("button", { name: /^Minutes:/ })) expect(button).toBeDisabled();
    await user.type(input, "5{Enter}");
    fireEvent.keyDown(input, { key: "End" });
    fireEvent.keyDown(input, { key: "Enter" });
    await user.click(screen.getByRole("button", { name: "Minutes: one more" }));
    expect(input).toHaveValue("60");
    expect(changes()).toBe("");
  });
});
