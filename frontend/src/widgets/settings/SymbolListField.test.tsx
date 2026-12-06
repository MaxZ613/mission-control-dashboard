import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { server } from "@/test/server";
import { PrivacyProvider, type PrivacyLevel } from "../privacy";
import { checkSymbol } from "../markets";
import type { FieldSpec } from "../types";
import { SymbolListField } from "./fields/SymbolListField";

const BASE = "http://127.0.0.1:8000";
type Spec = Extract<FieldSpec, { kind: "symbolList" }>;
const spec: Spec = { kind: "symbolList", key: "symbols", label: "Symbols", max: 4, validate: checkSymbol };

const ticker = (symbol: string) => ({
  symbol,
  name: `${symbol} CO`,
  price: 10,
  prev_close: 9,
  change: 1,
  change_pct: 1,
  history: [9, 10],
  history_period: "1d",
  session_high: 10,
  session_low: 9,
  fetched_at: "2026-11-14T12:00:00Z",
  stale: false,
  error: null,
});

/** The symbols the (MSW) backend knows; anything else is a 404, as the real route answers. */
function backend(known: string[] = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN"]): string[] {
  const asked: string[] = [];
  server.use(
    http.get(`${BASE}/api/finance/:symbol`, ({ params }) => {
      const symbol = String(params["symbol"]);
      asked.push(symbol);
      return known.includes(symbol)
        ? HttpResponse.json(ticker(symbol))
        : HttpResponse.json(
            { detail: { message: `unknown symbol: ${symbol}`, error: null } },
            { status: 404 },
          );
    }),
  );
  return asked;
}

function Harness({
  initial,
  fieldSpec = spec,
  masked = false,
  level = "off",
  onValue,
  onSubmit,
}: {
  initial: string[];
  fieldSpec?: Spec;
  masked?: boolean;
  level?: PrivacyLevel;
  onValue?: (value: string[]) => void;
  onSubmit?: () => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <PrivacyProvider level={level}>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          onSubmit?.();
        }}
      >
        <SymbolListField
          spec={fieldSpec}
          value={value}
          masked={masked}
          onChange={(next) => {
            setValue(next as string[]);
            onValue?.(next as string[]);
          }}
        />
        <output aria-label="value">{value.join(",")}</output>
      </form>
    </PrivacyProvider>
  );
}

const chips = () => within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem");
const order = () => screen.getByRole("status", { name: "value" }).textContent;
const input = () => screen.getByRole("textbox", { name: "Add a symbol" });

describe("symbolList field", () => {
  it("shows the symbols as chips, in order, with a remove and two move buttons each", () => {
    render(<Harness initial={["VOO", "SCHD"]} />);
    expect(chips().map((chip) => chip.textContent.replace(/[↑↓×]/g, ""))).toEqual(["VOO", "SCHD"]);
    expect(screen.getByRole("button", { name: "Remove VOO" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move VOO up" })).toBeDisabled(); // the first cannot go up
    expect(screen.getByRole("button", { name: "Move SCHD down" })).toBeDisabled(); // nor the last down
    expect(screen.getByRole("button", { name: "Move VOO down" })).toBeEnabled();
  });

  it("adds a symbol after the backend knows it: upper-cased, trimmed, and the box is cleared and keeps the focus", async () => {
    const asked = backend();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), " aapl ");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() => {
      expect(chips()).toHaveLength(2);
    });
    expect(asked).toEqual(["AAPL"]);
    expect(order()).toBe("VOO,AAPL");
    expect(input()).toHaveValue("");
    expect(input()).toHaveFocus();
  });

  it("Enter adds the symbol and does not submit the surrounding form", async () => {
    backend();
    const onSubmit = vi.fn();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} onSubmit={onSubmit} />);
    await user.type(input(), "msft{Enter}");
    await waitFor(() => {
      expect(order()).toBe("VOO,MSFT");
    });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("says Checking… while the lookup runs and disables Add", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(`${BASE}/api/finance/:symbol`, async () => {
        await gate;
        return HttpResponse.json(ticker("AAPL"));
      }),
    );
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), "AAPL");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("Checking…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    release();
    await waitFor(() => {
      expect(order()).toBe("VOO,AAPL");
    });
    expect(screen.queryByText("Checking…")).not.toBeInTheDocument();
  });

  it("an unknown symbol shows Couldn't find that symbol and is not added", async () => {
    backend();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), "ZZZZ{Enter}");
    expect(await screen.findByText("Couldn't find that symbol")).toBeInTheDocument();
    expect(order()).toBe("VOO");
    expect(input()).toHaveAttribute("aria-invalid", "true");
    await user.type(input(), "x"); // typing again clears the message
    expect(screen.queryByText("Couldn't find that symbol")).not.toBeInTheDocument();
  });

  it("a lookup that cannot be answered says so and adds nothing", async () => {
    server.use(http.get(`${BASE}/api/finance/:symbol`, () => HttpResponse.error()));
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), "AAPL{Enter}");
    expect(await screen.findByText("Couldn't check that symbol right now")).toBeInTheDocument();
    expect(order()).toBe("VOO");
  });

  it.each([
    ["has a space", "A B"],
    ["has a slash", "A/B"],
    ["has a comma", "A,B"],
  ])("a symbol that %s is refused without asking the backend", async (_name, text) => {
    const asked = backend();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), `${text}{Enter}`);
    expect(await screen.findByText(/Use letters, numbers/)).toBeInTheDocument();
    expect(asked).toEqual([]);
    expect(order()).toBe("VOO");
  });

  it("a symbol already in the list is refused, in any case", async () => {
    const asked = backend();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.type(input(), "voo{Enter}");
    expect(await screen.findByText("Already in the list")).toBeInTheDocument();
    expect(asked).toEqual([]);
  });

  it("an empty box adds nothing", async () => {
    const asked = backend();
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    await user.type(input(), "   {Enter}");
    expect(asked).toEqual([]);
    expect(order()).toBe("VOO");
  });

  it("works without a validate function (it then adds at once)", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} fieldSpec={{ ...spec, validate: undefined } as unknown as Spec} />);
    await user.type(input(), "anything{Enter}");
    await waitFor(() => {
      expect(order()).toBe("VOO,ANYTHING");
    });
  });

  it("stops at the maximum: the box is disabled and says so", () => {
    render(<Harness initial={["A1", "B2", "C3", "D4"]} />);
    expect(input()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    expect(screen.getByText("The list is full (4 symbols).")).toBeInTheDocument();
  });

  it("the maximum is never above 8, whatever the spec says", () => {
    render(
      <Harness
        initial={Array.from({ length: 8 }, (_, n) => `S${String(n)}`)}
        fieldSpec={{ ...spec, max: 50 }}
      />,
    );
    expect(input()).toBeDisabled();
  });

  it("removing the last-but-one frees a place again", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["A1", "B2", "C3", "D4"]} />);
    await user.click(screen.getByRole("button", { name: "Remove B2" }));
    expect(order()).toBe("A1,C3,D4");
    expect(input()).toBeEnabled();
    expect(input()).toHaveFocus(); // the pressed button is gone: the focus goes to the box
  });

  it("removing every symbol shows the hint to add one", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["VOO"]} />);
    await user.click(screen.getByRole("button", { name: "Remove VOO" }));
    expect(screen.getByText("Add at least one symbol.")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Symbols" })).not.toBeInTheDocument();
  });

  it("moves a symbol up and down, and the focus stays on the moved symbol's button", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["A1", "B2", "C3"]} />);
    await user.click(screen.getByRole("button", { name: "Move C3 up" }));
    expect(order()).toBe("A1,C3,B2");
    expect(screen.getByRole("button", { name: "Move C3 up" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Move C3 up" }));
    expect(order()).toBe("C3,A1,B2");
    expect(screen.getByRole("button", { name: "Move C3 down" })).toHaveFocus(); // the up button is now disabled
    await user.click(screen.getByRole("button", { name: "Move C3 down" }));
    expect(order()).toBe("A1,C3,B2");
  });

  it("when the names are masked the buttons and chips say 'item N' and the symbol is nowhere in the page", () => {
    render(<Harness initial={["SECRETSYM", "OTHERSYM"]} masked level="semi" />);
    expect(screen.getByRole("button", { name: "Remove item 1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move item 2 up" })).toBeInTheDocument();
    const list = screen.getByRole("list", { name: "Symbols" });
    expect(list.innerHTML).not.toContain("SECRETSYM");
    expect(list.innerHTML).not.toContain("OTHERSYM");
    expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(2);
  });

  it("a symbol the user types is shown in the box even when the list is masked", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["SECRETSYM"]} masked level="semi" />);
    await user.type(input(), "mine");
    expect(input()).toHaveValue("mine");
  });
});

describe("checkSymbol (the Markets validator)", () => {
  it("is null for a known symbol, the sentence for a 404, and rethrows anything else", async () => {
    backend(["AAPL"]);
    const signal = new AbortController().signal;
    expect(await checkSymbol("AAPL", signal)).toBeNull();
    expect(await checkSymbol("NOPE", signal)).toBe("Couldn't find that symbol");
    server.use(
      http.get(`${BASE}/api/finance/:symbol`, () =>
        HttpResponse.json({ detail: { message: "x", error: null } }, { status: 500 }),
      ),
    );
    await expect(checkSymbol("AAPL", signal)).rejects.toMatchObject({ status: 500 });
  });

  it("encodes the symbol in the path", async () => {
    let path = "";
    server.use(
      http.get(`${BASE}/api/finance/:symbol`, ({ request }) => {
        path = new URL(request.url).pathname;
        return HttpResponse.json(ticker("^GSPC"));
      }),
    );
    await checkSymbol("^GSPC", new AbortController().signal);
    expect(path).toBe("/api/finance/%5EGSPC");
  });
});
