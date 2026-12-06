import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useRef, useState, type ReactNode } from "react";
import styles from "./shell.module.css";
import { ErrorBoundary } from "./ErrorBoundary";
import { FullscreenProvider, useFullscreenState } from "./fullscreen";
import { TitleBar } from "./TitleBar";

function Frame({ children }: { children: ReactNode }) {
  const { isFullscreen } = useFullscreenState();
  const scroller = useRef<HTMLDivElement>(null);
  // The window has no native caption inside Tauri (plan §7), so the app draws one, except in fullscreen.
  const tauri = isTauri();
  // If the title bar throws, the app carries on without it (its own boundary below logs the error's name once).
  const [titleBarFailed, setTitleBarFailed] = useState(false);
  const titleBar = tauri && !isFullscreen && !titleBarFailed;

  // The page scrolls in this box, not the document; give it the keyboard (Space, PageDown) from the start.
  useEffect(() => {
    if (tauri) scroller.current?.focus({ preventScroll: true });
  }, [tauri]);

  return (
    <div
      className={`${styles["app"] ?? ""} ${tauri ? (styles["app-window"] ?? "") : ""}`}
      data-titlebar={titleBar ? "on" : "off"}
    >
      {titleBar && (
        <ErrorBoundary
          label="Title bar"
          fallback={() => null}
          onCaught={() => {
            setTitleBarFailed(true);
          }}
        >
          <TitleBar />
        </ErrorBoundary>
      )}
      <div
        ref={scroller}
        className={tauri ? styles["scroller"] : undefined}
        tabIndex={tauri ? -1 : undefined}
      >
        {children}
      </div>
    </div>
  );
}

/**
 * The window around the whole app, outside the backend gate so that the title bar (and F11) exist while the backend
 * starts or has failed: with no native caption the window could not otherwise be moved, minimised or closed.
 */
export function WindowFrame({ children }: { children: ReactNode }) {
  return (
    <FullscreenProvider>
      <Frame>{children}</Frame>
    </FullscreenProvider>
  );
}
