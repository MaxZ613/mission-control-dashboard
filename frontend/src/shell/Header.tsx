import type { ReactNode } from "react";
import { EditBar, EditButton, useEditStore } from "@/layout";
import { useResolvedTheme } from "@/theme/theme";
import { Button, IconButton, StatusPill, Tooltip } from "@/ui";
import { useSettings } from "@/settings";
import { useNow } from "@/widgets/clock";
import { ExitFullscreenIcon, EyeIcon, EyeOffIcon, FullscreenIcon, MoonIcon, SunIcon } from "./icons";
import styles from "./shell.module.css";
import { useConnection } from "./useConnection";
import { useFullscreenState } from "./fullscreen";

const pad = (n: number) => String(n).padStart(2, "0");

/** `HH:MM:SS` in local time. */
export function formatClock(date: Date): string {
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/** `Fri, Nov 13`. */
export function formatDate(date: Date): string {
  return date.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric" });
}

export function ConnectionPill() {
  const { tone, label } = useConnection();
  return (
    <StatusPill tone={tone} role="status" aria-label="Connection" className={styles["conn"] ?? ""}>
      {label}
    </StatusPill>
  );
}

export function PrivacyButton() {
  const privacy = useSettings((s) => s.privacy);
  const cycle = useSettings((s) => s.cyclePrivacy);
  const on = privacy !== "off";
  return (
    <Button aria-pressed={on} onClick={cycle} className={styles["privacy-btn"] ?? ""}>
      {on ? <EyeOffIcon /> : <EyeIcon />}
      <span>Privacy: {privacy}</span>
    </Button>
  );
}

export function ThemeButton() {
  const resolved = useResolvedTheme();
  const update = useSettings((s) => s.update);
  const next = resolved === "dark" ? "light" : "dark";
  return (
    <IconButton
      aria-label={`Switch to ${next} theme`}
      onClick={() => {
        update({ theme: next });
      }}
    >
      {resolved === "dark" ? <SunIcon /> : <MoonIcon />}
    </IconButton>
  );
}

/** Enters or leaves fullscreen (F11 does the same); not rendered where neither the Tauri window nor the browser can. */
export function FullscreenButton() {
  const { supported, isFullscreen, toggle } = useFullscreenState();
  if (!supported) return null;
  const name = isFullscreen ? "Exit full screen" : "Enter full screen";
  return (
    <Tooltip content={`${name} (F11)`}>
      <IconButton aria-label={name} onClick={toggle}>
        {isFullscreen ? <ExitFullscreenIcon /> : <FullscreenIcon />}
      </IconButton>
    </Tooltip>
  );
}

/** The dashboard header (mockup `Main.dc.html`): the layout's name and hint, then clock, date, connection and controls.
 * B6a: a page that is not a layout (the Agents page) has no Edit button (`editable` false) and may add its own control. */
export function Header({
  name,
  hint,
  editable = true,
  extra,
}: {
  name: string;
  hint: string;
  editable?: boolean;
  extra?: ReactNode;
}) {
  const now = new Date(useNow());
  const editing = useEditStore((s) => s.editing) && editable;
  return (
    <header className={styles["header"]}>
      <div className={styles["heading"]}>
        <h1 className={styles["title"]}>{name}</h1>
        <p className={styles["hint"]}>{hint}</p>
      </div>
      <div className={styles["clockbox"]}>
        <time className={`mono ${styles["clock"] ?? ""}`} dateTime={now.toISOString()}>
          {formatClock(now)}
        </time>
        <span className={styles["date"]}>{formatDate(now)}</span>
      </div>
      <div className={styles["controls"]}>
        {editing ? (
          <EditBar />
        ) : (
          <>
            <ConnectionPill />
            {extra}
            {editable && <EditButton />}
            <PrivacyButton />
            <ThemeButton />
            <FullscreenButton />
          </>
        )}
      </div>
    </header>
  );
}
