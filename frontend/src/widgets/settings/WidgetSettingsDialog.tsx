import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError } from "@/api/client";
import { saveWidgetSettings, useSaveWidgetSettings, useWidgetSettings } from "@/api/widgetSettings";
import { useSaveCardSettings } from "@/layout/cardSettings";
import { useEditStore } from "@/layout/edit/store";
import { limitMessage, toTypeLevel } from "@/layout/limits";
import { typeLevelSettings } from "@/layout/materialize";
import { useLayoutStore } from "@/layout/store";
import { Button, IconButton } from "@/ui";
import { useCard, useCardSettings, type CardInfo } from "../card";
import type { PrivacyLevel } from "../privacy";
import type { WidgetDefinition, WidgetSettingsSpec } from "../types";
import { SettingsForm } from "./SettingsForm";
import styles from "./settings.module.css";
import type { Draft } from "./values";

/** The sentence for a failed save: the backend's own words (they never contain a value), or why it could not be asked. */
export function saveErrorText(error: unknown): string {
  if (!(error instanceof ApiError)) return "Couldn't save the settings.";
  if (error.status === 0) return `Couldn't save the settings: ${error.message}`;
  if (error.status === 422)
    return `The settings were refused${error.error === null ? "" : ` (${error.error})`}.`;
  return `Couldn't save the settings: ${error.message}${error.error === null ? "" : ` (${error.error})`}.`;
}

function GearIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3h.1a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8v.1a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" />
    </svg>
  );
}

interface BodyProps {
  definition: WidgetDefinition;
  spec: WidgetSettingsSpec;
  privacy: PrivacyLevel;
  pending: boolean;
  error: string | null;
  onSave: (value: Draft) => void;
  onClose: () => void;
}

/** Loads the saved settings, then shows the form (mounted only while the dialog is open, so every opening starts fresh). */
function DialogBody({ definition, spec, privacy, pending, error, onSave, onClose }: BodyProps) {
  const saved = useWidgetSettings(definition.id, spec.schema);
  if (saved.status === "loading") return <p className={styles["note"]}>Loading…</p>;
  if (saved.status === "error")
    return (
      <>
        <p role="alert" className={styles["saveError"]}>
          {saved.error}
        </p>
        <div className={styles["buttons"]}>
          <Button onClick={onClose}>Close</Button>
        </div>
      </>
    );
  return (
    <SettingsForm
      spec={spec}
      initial={saved.value as Draft}
      privacy={privacy}
      pending={pending}
      error={error}
      onSave={onSave}
      onCancel={onClose}
    />
  );
}

interface CardBodyProps {
  definition: WidgetDefinition;
  spec: WidgetSettingsSpec;
  card: CardInfo;
  privacy: PrivacyLevel;
  /** A save is in flight (kept by the button, which must refuse to close the dialog meanwhile). */
  pending: boolean;
  setPending: (pending: boolean) => void;
  onClose: () => void;
}

/**
 * The dialog's body for a card: the form starts from what the card shows now (its own settings, else the type-level
 * default), "Set as default for new cards" also saves the type-level settings, and a change that would pass a cap (16
 * symbols, 4 places across all cards) is refused with a message before anything is saved. The card's own settings are
 * saved by `useSaveCardSettings` (into the edit draft while that layout is edited, else one layout save, rolled back on
 * failure); the default, if asked for, is saved after them.
 */
function CardDialogBody({ definition, spec, card, privacy, pending, setPending, onClose }: CardBodyProps) {
  const client = useQueryClient();
  const effective = useCardSettings(definition.id, spec.schema);
  const typeLevel = useWidgetSettings(definition.id, spec.schema);
  const saveCard = useSaveCardSettings();
  const [asDefault, setAsDefault] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const checkId = useId();

  if (effective.status === "loading" || effective.status === "none")
    return <p className={styles["note"]}>Loading…</p>;
  if (effective.status === "error")
    return (
      <>
        <p role="alert" className={styles["saveError"]}>
          The saved settings could not be read.
        </p>
        <div className={styles["buttons"]}>
          <Button onClick={onClose}>Close</Button>
        </div>
      </>
    );

  const save = async (value: Draft): Promise<void> => {
    // Every layout as the backend will hold it: the one being edited is its draft, not what was last saved.
    const edit = useEditStore.getState();
    const layouts = useLayoutStore
      .getState()
      .layouts.map((layout) =>
        edit.editing && edit.layoutId === layout.id ? { ...layout, items: [...edit.draft] } : layout,
      );
    const message = limitMessage(
      layouts,
      card.layoutId,
      card.item.id,
      definition.id,
      value,
      toTypeLevel(typeLevelSettings(client)),
    );
    if (message !== null) {
      setError(message);
      return;
    }
    setError(null);
    setPending(true);
    const saved = await saveCard({ layoutId: card.layoutId, itemId: card.item.id }, value);
    if (!saved.ok) {
      setError(saved.error);
      setPending(false);
      return;
    }
    if (asDefault) {
      try {
        await saveWidgetSettings(client, definition.id, value, spec.schema);
      } catch (failure: unknown) {
        setError(`Saved for this card. Couldn't set the default: ${saveErrorText(failure)}`);
        setPending(false);
        return;
      }
    }
    setPending(false);
    onClose();
  };

  return (
    <SettingsForm
      spec={spec}
      initial={effective.value}
      privacy={privacy}
      pending={pending}
      error={error}
      onSave={(value) => {
        void save(value);
      }}
      onCancel={onClose}
      alwaysChanged={asDefault && typeLevel.status === "ok"}
      extra={
        spec.cardOnly === true ? undefined : (
          <label htmlFor={checkId} className={styles["checkRow"]}>
            <input
              id={checkId}
              type="checkbox"
              checked={asDefault}
              disabled={pending}
              onChange={(event) => {
                setAsDefault(event.target.checked);
              }}
            />
            Set as default for new cards
          </label>
        )
      }
    />
  );
}

export interface WidgetSettingsButtonProps {
  definition: WidgetDefinition;
  spec: WidgetSettingsSpec;
  privacy: PrivacyLevel;
  className?: string;
}

/**
 * The gear in a Panel's header and the dialog it opens ("<Title> settings"). A Radix Dialog: focus is trapped inside and
 * returns to the gear on close, Esc and Cancel discard the draft, and nothing can close it while a save is in flight.
 * It renders whatever the widget's `settings` spec declares; there is no widget-specific code here.
 */
export function WidgetSettingsButton({ definition, spec, privacy, className }: WidgetSettingsButtonProps) {
  const [open, setOpen] = useState(false);
  const card = useCard();
  const [cardPending, setCardPending] = useState(false);
  const save = useSaveWidgetSettings(definition.id, spec.schema);
  const close = (): void => {
    setOpen(false);
    save.reset();
  };
  const title = `${definition.title} settings`;
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (next) setOpen(true);
        else if (!save.isPending && !cardPending) close();
      }}
    >
      <Dialog.Trigger asChild>
        <IconButton aria-label={title} {...(className === undefined ? {} : { className })}>
          <GearIcon />
        </IconButton>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content
          className={styles["content"]}
          onEscapeKeyDown={(event) => {
            // An open place list takes the Esc itself (it closes the list first).
            if (document.activeElement?.getAttribute("aria-expanded") === "true") event.preventDefault();
          }}
        >
          <Dialog.Title className={styles["title"]}>{title}</Dialog.Title>
          <Dialog.Description className={styles["description"]}>
            {card === null
              ? "Changes apply to this widget everywhere and are saved on this computer."
              : "Applies to this card only. Saved on this computer."}
          </Dialog.Description>
          {card === null ? (
            <DialogBody
              definition={definition}
              spec={spec}
              privacy={privacy}
              pending={save.isPending}
              error={save.isError ? saveErrorText(save.error) : null}
              onSave={(value) => {
                save.mutate(value, { onSuccess: close });
              }}
              onClose={close}
            />
          ) : (
            <CardDialogBody
              definition={definition}
              spec={spec}
              card={card}
              privacy={privacy}
              pending={cardPending}
              setPending={setCardPending}
              onClose={close}
            />
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
