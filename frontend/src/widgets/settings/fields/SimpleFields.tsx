import { useId } from "react";
import { Toggle } from "@/ui";
import type { FieldSpec } from "../../types";
import styles from "../settings.module.css";
import { asBool, asText } from "../values";
import type { FieldProps } from "./types";

type Of<K extends FieldSpec["kind"]> = Extract<FieldSpec, { kind: K }>;

/** A one-line text setting. */
export function TextField({ spec, value, onChange }: FieldProps<Of<"text">>) {
  const id = useId();
  return (
    <div className={styles["field"]}>
      <label htmlFor={id} className={styles["legend"]}>
        {spec.label}
      </label>
      <input
        id={id}
        className={styles["input"]}
        type="text"
        value={asText(value)}
        {...(spec.maxLength === undefined ? {} : { maxLength: spec.maxLength })}
        {...(spec.placeholder === undefined ? {} : { placeholder: spec.placeholder })}
        onChange={(event) => {
          onChange(event.target.value);
        }}
      />
    </div>
  );
}

export const NUMBER_HIDDEN = "Hidden: press Show values";

/**
 * A number setting. An empty box is `undefined`, so the widget's schema decides whether that is allowed. While the
 * dialog's values are masked the box holds no value (not even whether one is set) and can't be typed in, until "Show
 * values" (C8: a dollar limit is an amount).
 */
export function NumberField({ spec, value, onChange, masked }: FieldProps<Of<"number">>) {
  const id = useId();
  if (masked)
    return (
      <div className={styles["field"]}>
        <label htmlFor={id} className={styles["legend"]}>
          {spec.label}
        </label>
        <input
          id={id}
          className={styles["input"]}
          type="text"
          value=""
          placeholder={NUMBER_HIDDEN}
          readOnly
        />
      </div>
    );
  return (
    <div className={styles["field"]}>
      <label htmlFor={id} className={styles["legend"]}>
        {spec.label}
      </label>
      <input
        id={id}
        className={`${styles["input"] ?? ""} mono`}
        type="number"
        value={typeof value === "number" && Number.isFinite(value) ? value : ""}
        {...(spec.min === undefined ? {} : { min: spec.min })}
        {...(spec.max === undefined ? {} : { max: spec.max })}
        {...(spec.step === undefined ? {} : { step: spec.step })}
        onChange={(event) => {
          const text = event.target.value;
          const number = Number(text);
          onChange(text.trim() === "" || !Number.isFinite(number) ? undefined : number);
        }}
      />
    </div>
  );
}

/** One choice from a short list (a native select: keyboard and screen-reader behaviour for free). */
export function SelectField({ spec, value, onChange }: FieldProps<Of<"select">>) {
  const id = useId();
  const current = asText(value);
  return (
    <div className={styles["field"]}>
      <label htmlFor={id} className={styles["legend"]}>
        {spec.label}
      </label>
      <select
        id={id}
        className={styles["input"]}
        value={current}
        onChange={(event) => {
          onChange(event.target.value);
        }}
      >
        {!spec.options.some((option) => option.value === current) && <option value={current}>Choose…</option>}
        {spec.options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </div>
  );
}

/** An on / off setting. */
export function ToggleField({ spec, value, onChange }: FieldProps<Of<"toggle">>) {
  return (
    <div className={styles["field"]}>
      <Toggle
        label={spec.label}
        checked={asBool(value)}
        onCheckedChange={(checked) => {
          onChange(checked);
        }}
      />
    </div>
  );
}
