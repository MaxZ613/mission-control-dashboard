import type { ComponentPropsWithRef } from "react";
import styles from "./Button.module.css";

type ButtonProps = ComponentPropsWithRef<"button">;

function join(...names: (string | undefined)[]): string {
  return names.filter((name) => name !== undefined && name !== "").join(" ");
}

interface PillProps extends ButtonProps {
  variant?: "default" | "primary";
}

/** A pill button. Always `type="button"` unless overridden, so it never submits a surrounding form by accident. */
export function Button({ variant = "default", className, type = "button", ...rest }: PillProps) {
  return (
    <button
      {...rest}
      type={type}
      className={join(styles["btn"], variant === "primary" ? styles["primary"] : undefined, className)}
    />
  );
}

interface IconButtonProps extends ButtonProps {
  /** Required: an icon alone has no text for a screen reader. */
  "aria-label": string;
}

export function IconButton({ className, type = "button", ...rest }: IconButtonProps) {
  return <button {...rest} type={type} className={join(styles["icon"], className)} />;
}

interface NavItemProps extends ButtonProps {
  active?: boolean;
}

/** A sidebar entry. The active one carries `aria-current="page"` and the accent bar. */
export function NavItem({ active = false, className, type = "button", ...rest }: NavItemProps) {
  return (
    <button
      {...rest}
      type={type}
      aria-current={active ? "page" : undefined}
      className={join(styles["nav"], active ? styles["on"] : undefined, className)}
    />
  );
}
