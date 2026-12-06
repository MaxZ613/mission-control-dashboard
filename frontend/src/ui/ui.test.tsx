import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as RadixTooltip from "@radix-ui/react-tooltip";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  Button,
  Card,
  Chip,
  IconButton,
  NavItem,
  Row,
  Segmented,
  StatusPill,
  SwatchGroup,
  Toggle,
  Tooltip,
} from ".";

describe("Card", () => {
  it("is a named region, by aria-label or by its header title, and shows the meta text", () => {
    const { rerender } = render(<Card aria-label="System">body</Card>);
    expect(screen.getByRole("region", { name: "System" })).toHaveTextContent("body");

    rerender(<Card header={{ title: "Weather", meta: "58 s ago" }}>sunny</Card>);
    expect(screen.getByRole("region", { name: "Weather" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Weather" })).toBeInTheDocument();
    expect(screen.getByText("58 s ago")).toBeInTheDocument();
  });

  it("scrollBody puts what is below the header in a body of its own, so the header stays when it scrolls", () => {
    render(
      <Card header={{ title: "Log" }} scrollBody>
        <p>line one</p>
        <p>line two</p>
      </Card>,
    );
    const body = screen.getByText("line one").parentElement;
    expect(body).toHaveAttribute("data-card-body");
    expect(body).toContainElement(screen.getByText("line two"));
    expect(body).not.toContainElement(screen.getByRole("heading", { name: "Log" }));
  });

  it("without scrollBody there is no extra wrapper", () => {
    render(<Card header={{ title: "T" }}>plain</Card>);
    expect(screen.getByText("plain").hasAttribute("data-card-body")).toBe(false);
    expect(screen.getByText("plain").tagName).toBe("SECTION");
  });

  it("can be a plain div (no landmark)", () => {
    render(
      <Card as="div" header={{ title: "T" }}>
        plain
      </Card>,
    );
    expect(screen.getByText("plain")).not.toHaveAttribute("aria-labelledby");
    expect(screen.queryByRole("region")).not.toBeInTheDocument();
    expect(screen.getByText("plain")).toBeInTheDocument();
  });
});

describe("buttons", () => {
  it("Button clicks, is a button by default (never submits), and can be disabled", async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    const onSubmit = vi.fn((event: React.SubmitEvent) => {
      event.preventDefault();
    });
    render(
      <form onSubmit={onSubmit}>
        <Button onClick={onClick}>Save</Button>
        <Button variant="primary" disabled>
          Locked
        </Button>
      </form>,
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(onSubmit).not.toHaveBeenCalled();
    const locked = screen.getByRole("button", { name: "Locked" });
    expect(locked).toBeDisabled();
    await user.click(locked);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("Button works from the keyboard with Enter and Space", async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(<Button onClick={onClick}>Go</Button>);
    await user.tab();
    expect(screen.getByRole("button", { name: "Go" })).toHaveFocus();
    await user.keyboard("{Enter}");
    await user.keyboard(" ");
    expect(onClick).toHaveBeenCalledTimes(2);
  });

  it("IconButton is named by its aria-label; NavItem marks the active page and forwards refs", async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    const ref = { current: null as HTMLButtonElement | null };
    render(
      <>
        <IconButton aria-label="Settings" onClick={onClick}>
          ⚙
        </IconButton>
        <NavItem active>Overview</NavItem>
        <NavItem ref={ref}>Focus</NavItem>
      </>,
    );
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Overview" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Focus" })).not.toHaveAttribute("aria-current");
    expect(ref.current).toBe(screen.getByRole("button", { name: "Focus" }));
  });
});

function ControlledToggle({ disabled = false }: { disabled?: boolean }) {
  const [on, setOn] = useState(false);
  return <Toggle label="Privacy" checked={on} onCheckedChange={setOn} disabled={disabled} />;
}

describe("Toggle", () => {
  it("with hideLabel the label is not drawn but still names the switch", () => {
    render(<Toggle label="Animations" hideLabel checked onCheckedChange={() => undefined} />);
    expect(screen.getByRole("switch", { name: "Animations" })).toBeChecked();
    expect(screen.getByText("Animations")).toBeInTheDocument(); // present for assistive tech (visually hidden)
  });

  it("is a switch named by its label; click, Space and Enter flip it", async () => {
    const user = userEvent.setup();
    render(<ControlledToggle />);
    const toggle = screen.getByRole("switch", { name: "Privacy" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "true");
    toggle.focus();
    await user.keyboard(" ");
    expect(toggle).toHaveAttribute("aria-checked", "false");
    await user.keyboard("{Enter}");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    await user.click(screen.getByText("Privacy"));
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });

  it("ignores arrows with a modifier held (Radix does too), so focus and choice never part", async () => {
    const user = userEvent.setup();
    render(<ControlledSegmented />);
    await user.tab();
    await user.keyboard("{Shift>}{ArrowRight}{/Shift}");
    expect(screen.getByRole("radio", { name: "Dark" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Dark" })).toHaveFocus();
  });

  it("does nothing when disabled", async () => {
    const user = userEvent.setup();
    render(<ControlledToggle disabled />);
    const toggle = screen.getByRole("switch", { name: "Privacy" });
    expect(toggle).toBeDisabled();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });
});

const themes = [
  { value: "dark", label: "Dark" },
  { value: "light", label: "Light" },
  { value: "system", label: "System" },
] as const;

function ControlledSegmented({ onChange }: { onChange?: (value: string) => void }) {
  const [value, setValue] = useState<(typeof themes)[number]["value"]>("dark");
  return (
    <Segmented
      label="Theme"
      options={themes}
      value={value}
      onValueChange={(next) => {
        setValue(next);
        onChange?.(next);
      }}
    />
  );
}

describe("Segmented", () => {
  it("is a named group of radios; click chooses, and the chosen one cannot be un-chosen", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<ControlledSegmented onChange={onChange} />);
    expect(screen.getByRole("radiogroup", { name: "Theme" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Dark" })).toBeChecked();
    await user.click(screen.getByRole("radio", { name: "Light" }));
    expect(screen.getByRole("radio", { name: "Light" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Dark" })).not.toBeChecked();
    await user.click(screen.getByRole("radio", { name: "Light" }));
    expect(screen.getByRole("radio", { name: "Light" })).toBeChecked();
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenCalledWith("light");
  });

  it("the arrow keys move the focus AND choose, as a radio group does (F2-1); Tab enters at the chosen one", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<ControlledSegmented onChange={onChange} />);
    await user.tab();
    expect(screen.getByRole("radio", { name: "Dark" })).toHaveFocus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("radio", { name: "Light" })).toHaveFocus();
    expect(screen.getByRole("radio", { name: "Light" })).toBeChecked();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("radio", { name: "System" })).toBeChecked();
    await user.keyboard("{ArrowRight}"); // wraps
    expect(screen.getByRole("radio", { name: "Dark" })).toBeChecked();
    await user.keyboard("{ArrowLeft}"); // wraps back
    expect(screen.getByRole("radio", { name: "System" })).toBeChecked();
    await user.keyboard("{Home}");
    expect(screen.getByRole("radio", { name: "Dark" })).toBeChecked();
    await user.keyboard("{End}");
    expect(screen.getByRole("radio", { name: "System" })).toBeChecked();
    expect(onChange).toHaveBeenLastCalledWith("system");
    // Tabbing away and back lands on the chosen segment.
    await user.tab();
    await user.tab({ shift: true });
    expect(screen.getByRole("radio", { name: "System" })).toHaveFocus();
  });

  it("does nothing when disabled", async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(<Segmented label="Theme" options={themes} value="dark" onValueChange={onValueChange} disabled />);
    await user.click(screen.getByRole("radio", { name: "Light" }));
    expect(onValueChange).not.toHaveBeenCalled();
  });
});

const accents = [
  { value: "cyan", label: "Cyan", color: "#22d3ee" },
  { value: "violet", label: "Violet", color: "#a78bfa" },
  { value: "emerald", label: "Emerald", color: "#34d399" },
] as const;

function ControlledSwatches() {
  const [value, setValue] = useState<(typeof accents)[number]["value"]>("cyan");
  return <SwatchGroup label="Accent" options={accents} value={value} onValueChange={setValue} />;
}

describe("SwatchGroup", () => {
  it("is a radiogroup of named swatches; click and arrow keys choose", async () => {
    const user = userEvent.setup();
    render(<ControlledSwatches />);
    expect(screen.getByRole("radiogroup", { name: "Accent" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Cyan" })).toBeChecked();
    await user.click(screen.getByRole("radio", { name: "Emerald" }));
    expect(screen.getByRole("radio", { name: "Emerald" })).toBeChecked();
    // Clicking the chosen swatch again keeps it chosen.
    await user.click(screen.getByRole("radio", { name: "Emerald" }));
    expect(screen.getByRole("radio", { name: "Emerald" })).toBeChecked();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("radio", { name: "Violet" })).toHaveFocus();
    expect(screen.getByRole("radio", { name: "Violet" })).toBeChecked(); // chosen by the arrow itself (F2-1)
    expect(screen.getByRole("radio", { name: "Cyan" })).not.toBeChecked();
    await user.keyboard("{ArrowDown}{ArrowUp}{Home}");
    expect(screen.getByRole("radio", { name: "Cyan" })).toBeChecked();
  });
});

describe("Chip, StatusPill and Row", () => {
  it("render their content", () => {
    render(
      <>
        <Chip>Pro</Chip>
        <StatusPill tone="ok">CONNECTED</StatusPill>
        <StatusPill tone="bad">Disconnected</StatusPill>
        <Row>
          <span>Theme</span>
          <span>Dark</span>
        </Row>
      </>,
    );
    expect(screen.getByText("Pro")).toBeInTheDocument();
    expect(screen.getByText("CONNECTED")).toHaveAttribute("data-tone", "ok");
    expect(screen.getByText("Disconnected")).toHaveAttribute("data-tone", "bad");
    expect(screen.getByText("Theme")).toBeInTheDocument();
  });

  it("StatusPill's dot is hidden from assistive tech, so the text alone is read", () => {
    render(<StatusPill tone="warn">Stale</StatusPill>);
    expect(screen.getByText("Stale")).toHaveTextContent(/^Stale$/);
    expect(document.querySelector("[aria-hidden='true']")).toBeInTheDocument();
  });
});

describe("Tooltip", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("opens on keyboard focus with the description, and closes on Escape", async () => {
    const user = userEvent.setup();
    render(
      <RadixTooltip.Provider>
        <Tooltip content="Last fetch failed" delay={0}>
          <button type="button">Stale</button>
        </Tooltip>
      </RadixTooltip.Provider>,
    );
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    await user.tab();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Last fetch failed");
    expect(screen.getByRole("button", { name: "Stale" })).toHaveAccessibleDescription("Last fetch failed");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
});
