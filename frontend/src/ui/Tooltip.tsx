import * as RadixTooltip from "@radix-ui/react-tooltip";
import type { ReactElement, ReactNode } from "react";
import styles from "./Tooltip.module.css";

interface TooltipProps {
  content: ReactNode;
  /** The element the tooltip describes; it must accept a ref and focus (a button, a link). */
  children: ReactElement;
  /** Opening delay in ms (default 300). */
  delay?: number;
}

/**
 * A Radix tooltip: opens on hover and on keyboard focus, closes on Escape. It needs one `Tooltip.Provider` above it
 * (`main.tsx` mounts it once for the app; tests and the gallery mount their own).
 */
export function Tooltip({ content, children, delay = 300 }: TooltipProps) {
  return (
    <RadixTooltip.Root delayDuration={delay}>
      <RadixTooltip.Trigger asChild>{children}</RadixTooltip.Trigger>
      <RadixTooltip.Portal>
        <RadixTooltip.Content className={styles["content"]} sideOffset={6}>
          {content}
        </RadixTooltip.Content>
      </RadixTooltip.Portal>
    </RadixTooltip.Root>
  );
}
