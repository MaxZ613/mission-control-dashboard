import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  isMasked,
  maskAmount,
  maskName,
  nextPrivacy,
  Private,
  PrivacyProvider,
  PRIVACY_LEVELS,
  redactionLength,
  usePrivacy,
  type PrivacyLevel,
} from "./privacy";

describe("privacy levels", () => {
  it("cycle off → semi → full → off", () => {
    expect(nextPrivacy("off")).toBe("semi");
    expect(nextPrivacy("semi")).toBe("full");
    expect(nextPrivacy("full")).toBe("off");
    expect(PRIVACY_LEVELS).toEqual(["off", "semi", "full"]);
  });

  it("names are masked at semi and full, amounts at full only (plan §5.3)", () => {
    expect(PRIVACY_LEVELS.map((level) => isMasked("names", level))).toEqual([false, true, true]);
    expect(PRIVACY_LEVELS.map((level) => isMasked("amounts", level))).toEqual([false, false, true]);
    expect(PRIVACY_LEVELS.map((level) => isMasked("alias", level))).toEqual([false, false, true]); // V1 shows the alias at semi
  });
});

describe("maskName and maskAmount", () => {
  it.each<[PrivacyLevel, string, string]>([
    ["off", "VOO", "VOO"],
    ["semi", "VOO", "████"],
    ["full", "Vanguard S&P 500", "████████████████"],
  ])("maskName at %s: %s", (level, text, expected) => {
    expect(maskName(text, level)).toBe(expected);
  });

  it.each<[PrivacyLevel, string]>([
    ["off", "$693.38"],
    ["semi", "$693.38"],
    ["full", "███████"],
  ])("maskAmount at %s keeps the amount until full", (level, expected) => {
    expect(maskAmount("$693.38", level)).toBe(expected);
  });

  it("a masked text never contains the original", () => {
    expect(maskName("Confidential-Merger-Memo", "semi")).not.toContain("Confidential");
    expect(maskAmount("$1,234.56", "full")).not.toMatch(/[0-9$]/);
  });

  it("the redaction is about as long as the text, within 4 to 40 characters", () => {
    expect(redactionLength(0)).toBe(4);
    expect(redactionLength(12)).toBe(12);
    expect(redactionLength(500)).toBe(40);
  });
});

function Probe() {
  return <p data-testid="level">{usePrivacy()}</p>;
}

describe("<Private>", () => {
  it("shows the text when it is not masked", () => {
    render(
      <PrivacyProvider level="semi">
        <p>
          <Private level="amounts">$693.38</Private>
        </p>
      </PrivacyProvider>,
    );
    expect(screen.getByText("$693.38")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "hidden" })).not.toBeInTheDocument();
  });

  it.each<[PrivacyLevel, "names" | "amounts" | "alias"]>([
    ["full", "alias"],
    ["semi", "names"],
    ["full", "names"],
    ["full", "amounts"],
  ])(
    "at %s, %s become a bar named 'hidden', and the text is gone from the DOM, its attributes included",
    (level, kind) => {
      const secret = "Demo Secret Task Alpha";
      const { container } = render(
        <PrivacyProvider level={level}>
          <p>
            <Private level={kind}>{secret}</Private>
          </p>
        </PrivacyProvider>,
      );
      const bar = screen.getByRole("img", { name: "hidden" });
      expect(bar).toBeEmptyDOMElement();
      expect(bar).not.toHaveAttribute("title");
      expect(container.innerHTML).not.toContain("Secret");
      expect(container.textContent).toBe("");
      // Width follows the text's length (in characters), so the layout does not jump.
      expect(bar.style.width).toBe(`${String(secret.length)}ch`);
    },
  );

  it("a decorative bar is hidden from assistive tech, still empty, and still the same width", () => {
    const { container } = render(
      <PrivacyProvider level="semi">
        <p>
          <Private level="names" decorative>
            Secret words
          </Private>
        </p>
      </PrivacyProvider>,
    );
    expect(screen.queryByRole("img", { name: "hidden" })).not.toBeInTheDocument();
    const bar = container.querySelector("span[aria-hidden='true']");
    expect(bar).toBeEmptyDOMElement();
    expect((bar as HTMLElement).style.width).toBe("12ch");
    expect(container.innerHTML).not.toContain("Secret");
  });

  it("a decorative text is shown as it is when not masked", () => {
    render(
      <PrivacyProvider level="off">
        <Private level="names" decorative>
          Visible words
        </Private>
      </PrivacyProvider>,
    );
    expect(screen.getByText("Visible words")).toBeInTheDocument();
  });

  it("defaults to off outside a provider, and the provider's level is readable", () => {
    const { rerender } = render(<Probe />);
    expect(screen.getByTestId("level")).toHaveTextContent("off");
    rerender(
      <PrivacyProvider level="full">
        <Probe />
      </PrivacyProvider>,
    );
    expect(screen.getByTestId("level")).toHaveTextContent("full");
  });
});
