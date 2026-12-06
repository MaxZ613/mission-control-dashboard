import * as Switch from "@radix-ui/react-switch";
import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { useId, type ComponentPropsWithRef } from "react";
import styles from "./Toggle.module.css";

interface ToggleProps extends Omit<ComponentPropsWithRef<typeof Switch.Root>, "children"> {
  label: string;
  /** Another element is a `<label htmlFor={id}>` for this switch (a whole row's text, so a click on it flips the switch): draw no label here. Needs `id`. */
  externalLabel?: boolean;
  /** The label stays the switch's accessible name but is not drawn (the row beside it already says it). */
  hideLabel?: boolean;
}

/** A labelled on/off switch (Radix Switch: role "switch", Space and Enter toggle it). */
export function Toggle({
  label,
  hideLabel = false,
  externalLabel = false,
  id: given,
  className,
  ...rest
}: ToggleProps) {
  const generated = useId();
  const id = given ?? generated;
  return (
    <span className={styles["wrap"]}>
      <Switch.Root
        {...rest}
        id={id}
        className={className === undefined ? styles["tog"] : `${styles["tog"] ?? ""} ${className}`}
      >
        <Switch.Thumb className={styles["thumb"]} />
      </Switch.Root>
      {externalLabel ? null : hideLabel ? (
        <VisuallyHidden asChild>
          <label htmlFor={id}>{label}</label>
        </VisuallyHidden>
      ) : (
        <label htmlFor={id} className={styles["label"]}>
          {label}
        </label>
      )}
    </span>
  );
}
