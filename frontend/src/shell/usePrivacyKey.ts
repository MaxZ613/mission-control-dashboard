import { useEffect } from "react";
import { useSettings } from "@/settings";

/** Whether keystrokes belong to the focused element (typing in a field must not trigger a shortcut). */
function isEditable(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return (
    target.isContentEditable ||
    target.closest('[contenteditable]:not([contenteditable="false"])') !== null ||
    target.tagName === "INPUT" ||
    target.tagName === "TEXTAREA" ||
    target.tagName === "SELECT"
  );
}

/** The P key cycles the privacy level (V1's hotkey). Ignored in fields and with Ctrl, Alt or Meta held. It is the only global key. */
export function usePrivacyKey(): void {
  const cycle = useSettings((s) => s.cyclePrivacy);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== "p" || event.repeat) return;
      if (event.ctrlKey || event.altKey || event.metaKey || isEditable(event.target)) return;
      cycle();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [cycle]);
}
