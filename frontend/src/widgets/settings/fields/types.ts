import type { FieldSpec } from "../../types";

/** What every field renderer receives. */
export interface FieldProps<S extends FieldSpec = FieldSpec> {
  spec: S;
  value: unknown;
  onChange: (value: unknown) => void;
  /** The dialog's current values are masked (privacy `semi` or `full`, and "Show" not pressed). */
  masked: boolean;
}
