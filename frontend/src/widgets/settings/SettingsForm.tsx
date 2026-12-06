import { useState, type ReactNode, type SyntheticEvent } from "react";
import { Button } from "@/ui";
import { isMasked, PrivacyProvider, type PrivacyLevel } from "../privacy";
import type { FieldSpec, WidgetSettingsSpec } from "../types";
import { LocationField } from "./fields/LocationField";
import { NumberField, SelectField, TextField, ToggleField } from "./fields/SimpleFields";
import { SymbolListField } from "./fields/SymbolListField";
import styles from "./settings.module.css";
import { sameValue, type Draft } from "./values";

interface FieldsProps {
  fields: readonly FieldSpec[];
  draft: Draft;
  masked: boolean;
  onField: (key: string, value: unknown) => void;
}

/** Draws each field of a spec by its kind. Nothing here knows a widget: a new widget only declares fields. */
export function SettingsFields({ fields, draft, masked, onField }: FieldsProps) {
  return (
    <>
      {fields.map((field) => {
        const common = {
          value: draft[field.key],
          masked,
          onChange: (value: unknown) => {
            onField(field.key, value);
          },
        };
        switch (field.kind) {
          case "symbolList":
            return <SymbolListField key={field.key} spec={field} {...common} />;
          case "location":
            return <LocationField key={field.key} spec={field} {...common} />;
          case "text":
            return <TextField key={field.key} spec={field} {...common} />;
          case "number":
            return <NumberField key={field.key} spec={field} {...common} />;
          case "select":
            return <SelectField key={field.key} spec={field} {...common} />;
          case "toggle":
            return <ToggleField key={field.key} spec={field} {...common} />;
        }
      })}
    </>
  );
}

export interface SettingsFormProps {
  spec: WidgetSettingsSpec;
  /** What is saved now. The form edits a copy; Cancel (or Esc) throws the copy away. */
  initial: Draft;
  privacy: PrivacyLevel;
  /** A save is in flight (Save shows "Saving…"; the buttons are disabled). */
  pending: boolean;
  /** The sentence for a failed save, shown inline; the draft is kept so the user can retry. */
  error: string | null;
  onSave: (value: Draft) => void;
  onCancel: () => void;
  /** Extra content between the fields and the buttons (the card dialog's "Set as default" checkbox). */
  extra?: ReactNode;
  /** Makes Save available although the draft equals what is saved (the extra content has something to save). */
  alwaysChanged?: boolean;
}

/**
 * The generic settings form: the spec's fields, a Save that is disabled while the draft is invalid (the spec's zod
 * schema) or unchanged, and Cancel. At privacy `semi` and `full` the *current values* are masked until the user presses
 * "Show values" inside the dialog (what they type or pick is their own input).
 */
export function SettingsForm({
  spec,
  initial,
  privacy,
  pending,
  error,
  onSave,
  onCancel,
  extra,
  alwaysChanged = false,
}: SettingsFormProps) {
  const [draft, setDraft] = useState<Draft>(initial);
  const [revealed, setRevealed] = useState(false);
  const needsMask = isMasked("names", privacy);
  const masked = needsMask && !revealed;
  const parsed = spec.schema.safeParse(draft);
  const changed = alwaysChanged || !sameValue(draft, initial);

  const submit = (event: SyntheticEvent): void => {
    event.preventDefault();
    if (parsed.success && changed && !pending) onSave(parsed.data as Draft);
  };

  return (
    <form onSubmit={submit} className={styles["form"]} noValidate>
      {needsMask && (
        <div className={styles["reveal"]}>
          <span className={styles["revealText"]}>
            {masked ? "Current values are hidden." : "Current values are showing."}
          </span>
          <Button
            onClick={() => {
              setRevealed(!revealed);
            }}
          >
            {masked ? "Show values" : "Hide values"}
          </Button>
        </div>
      )}
      <PrivacyProvider level={masked ? privacy : "off"}>
        <SettingsFields
          fields={spec.fields}
          draft={draft}
          masked={masked}
          onField={(key, value) => {
            setDraft((previous) => ({ ...previous, [key]: value }));
          }}
        />
      </PrivacyProvider>
      {extra}
      {error !== null && (
        <p role="alert" className={styles["saveError"]}>
          {error}
        </p>
      )}
      <div className={styles["buttons"]}>
        <Button disabled={pending} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" disabled={!parsed.success || !changed || pending}>
          {pending ? "Saving…" : "Save"}
        </Button>
      </div>
    </form>
  );
}
