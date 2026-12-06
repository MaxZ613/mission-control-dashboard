import { useEffect, useId, useRef, useState } from "react";
import { MAX_SYMBOLS, SYMBOL_PATTERN } from "@/api/schemas";
import { Button, IconButton } from "@/ui";
import { Private } from "../../privacy";
import type { FieldSpec } from "../../types";
import styles from "../settings.module.css";
import { asStringList } from "../values";
import type { FieldProps } from "./types";

type SymbolListSpec = Extract<FieldSpec, { kind: "symbolList" }>;

type Status = { kind: "idle" } | { kind: "checking" } | { kind: "error"; message: string };

const move = (items: string[], from: number, to: number): string[] => {
  const next = [...items];
  const [item] = next.splice(from, 1);
  if (item !== undefined) next.splice(to, 0, item);
  return next;
};

/**
 * A list of symbols as chips with remove and up / down buttons (no drag), and a box to add one: Enter or Add checks the
 * symbol (the spec's `validate`, for Markets a lookup on the backend) and adds it. Names go through `<Private>`, so the
 * dialog's privacy rule (masked until "Show") applies; the button names then say "item 2", never the symbol.
 */
export function SymbolListField({ spec, value, onChange, masked }: FieldProps<SymbolListSpec>) {
  const symbols = asStringList(value);
  const max = Math.min(spec.max, MAX_SYMBOLS);
  const inputId = useId();
  const hintId = useId();
  const [text, setText] = useState("");
  const [status, setStatus] = useState<Status>({ kind: "idle" });
  const inputRef = useRef<HTMLInputElement>(null);
  const rows = useRef(new Map<string, HTMLLIElement>()); // by symbol, kept out of the DOM (a data attribute would leak a masked symbol)
  const latest = useRef(symbols);
  const abort = useRef<AbortController | null>(null);
  const refocus = useRef<{ symbol: string; action: "up" | "down" } | "input" | null>(null);

  useEffect(() => {
    latest.current = symbols; // the async add below must see the list as it is when its check finishes
  });

  useEffect(
    () => () => {
      abort.current?.abort();
    },
    [],
  );

  // After a move or remove the pressed button may have been re-created: put the focus back where the user was (on the
  // moved symbol's button of the same kind, or the other one when that is now disabled; the box after a remove).
  useEffect(() => {
    const target = refocus.current;
    refocus.current = null;
    if (target === null) return;
    if (target !== "input") {
      const row = rows.current.get(target.symbol);
      const other = target.action === "up" ? "down" : "up";
      const button =
        row?.querySelector<HTMLButtonElement>(`button[data-action="${target.action}"]:not(:disabled)`) ??
        row?.querySelector<HTMLButtonElement>(`button[data-action="${other}"]:not(:disabled)`);
      if (button !== undefined && button !== null) {
        button.focus();
        return;
      }
    }
    inputRef.current?.focus();
  });

  const add = async (): Promise<void> => {
    const symbol = text.trim().toUpperCase();
    if (symbol === "") return;
    /** The first thing that stops this symbol being added, as a sentence; null when it can be. */
    const refusal = (): string | null => {
      if (!SYMBOL_PATTERN.test(symbol)) return "Use letters, numbers and . ^ = - (up to 12)";
      if (latest.current.includes(symbol)) return "Already in the list";
      if (latest.current.length >= max) return `At most ${String(max)} symbols`;
      return null;
    };
    const first = refusal();
    if (first !== null) {
      setStatus({ kind: "error", message: first });
      return;
    }
    if (spec.validate !== undefined) {
      abort.current?.abort();
      const controller = new AbortController();
      abort.current = controller;
      setStatus({ kind: "checking" });
      let problem: string | null;
      try {
        problem = await spec.validate(symbol, controller.signal);
      } catch {
        if (!controller.signal.aborted)
          setStatus({ kind: "error", message: "Couldn't check that symbol right now" });
        return;
      }
      if (controller.signal.aborted) return;
      const second = problem ?? refusal();
      if (second !== null) {
        setStatus({ kind: "error", message: second });
        return;
      }
    }
    onChange([...latest.current, symbol]);
    setText("");
    setStatus({ kind: "idle" });
    inputRef.current?.focus();
  };

  const full = symbols.length >= max;
  const name = (symbol: string, index: number): string => (masked ? `item ${String(index + 1)}` : symbol);

  return (
    <fieldset className={styles["field"]}>
      <legend className={styles["legend"]}>{spec.label}</legend>
      {symbols.length === 0 ? (
        <p className={styles["empty"]}>Add at least one symbol.</p>
      ) : (
        <ul className={styles["chips"]} aria-label={spec.label}>
          {symbols.map((symbol, index) => (
            <li
              key={symbol}
              className={styles["chip"]}
              ref={(element) => {
                if (element === null) rows.current.delete(symbol);
                else rows.current.set(symbol, element);
              }}
            >
              <span className={`${styles["chipText"] ?? ""} mono`}>
                <Private level="names">{symbol}</Private>
              </span>
              <IconButton
                aria-label={`Move ${name(symbol, index)} up`}
                className={styles["tiny"] ?? ""}
                disabled={index === 0}
                data-action="up"
                onClick={() => {
                  refocus.current = { symbol, action: "up" };
                  onChange(move(symbols, index, index - 1));
                }}
              >
                <span aria-hidden="true">↑</span>
              </IconButton>
              <IconButton
                aria-label={`Move ${name(symbol, index)} down`}
                className={styles["tiny"] ?? ""}
                disabled={index === symbols.length - 1}
                data-action="down"
                onClick={() => {
                  refocus.current = { symbol, action: "down" };
                  onChange(move(symbols, index, index + 1));
                }}
              >
                <span aria-hidden="true">↓</span>
              </IconButton>
              <IconButton
                aria-label={`Remove ${name(symbol, index)}`}
                className={styles["tiny"] ?? ""}
                data-action="remove"
                onClick={() => {
                  refocus.current = "input";
                  onChange(symbols.filter((_, at) => at !== index));
                }}
              >
                <span aria-hidden="true">×</span>
              </IconButton>
            </li>
          ))}
        </ul>
      )}
      <div className={styles["addRow"]}>
        <label htmlFor={inputId} className={styles["srOnly"]}>
          Add a symbol
        </label>
        <input
          ref={inputRef}
          id={inputId}
          className={`${styles["input"] ?? ""} mono`}
          value={text}
          placeholder={full ? `Up to ${String(max)} symbols` : "Add a symbol, e.g. AAPL"}
          disabled={full}
          autoComplete="off"
          autoCapitalize="characters"
          spellCheck={false}
          maxLength={12}
          aria-describedby={hintId}
          aria-invalid={status.kind === "error" ? true : undefined}
          onChange={(event) => {
            setText(event.target.value);
            if (status.kind === "error") setStatus({ kind: "idle" });
          }}
          onKeyDown={(event) => {
            if (event.key !== "Enter") return;
            event.preventDefault(); // Enter adds the symbol; it never submits the dialog
            void add();
          }}
        />
        <Button
          disabled={full || text.trim() === "" || status.kind === "checking"}
          onClick={() => void add()}
        >
          Add
        </Button>
      </div>
      <p id={hintId} className={styles["hint"]} role="status">
        {status.kind === "checking" && "Checking…"}
        {status.kind === "error" && <span className={styles["error"]}>{status.message}</span>}
        {status.kind === "idle" && full && `The list is full (${String(max)} symbols).`}
      </p>
    </fieldset>
  );
}
