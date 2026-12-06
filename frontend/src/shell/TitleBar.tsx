import { getCurrentWindow } from "@tauri-apps/api/window";
import { useEffect, useState } from "react";
import { AppMark } from "./AppMark";
import { CloseGlyph, MaximizeGlyph, MinimizeGlyph, RestoreGlyph } from "./icons";
import styles from "./shell.module.css";

/**
 * The window's own title bar (the native caption is off, `decorations: false`). Tauri-only: Shell renders it only
 * inside Tauri and not in fullscreen. The bar and the brand are drag regions (a double-click on them maximises or
 * restores, and dragging to a screen edge snaps, both handled by the OS through Tauri); the buttons are not.
 * Close goes through `window.close()`, the same path as Alt+F4, so the backend's graceful shutdown still runs.
 */
export function TitleBar() {
  const [maximized, setMaximized] = useState(false);

  useEffect(() => {
    const win = getCurrentWindow();
    let alive = true;
    const sync = () => {
      void win.isMaximized().then((value) => {
        if (alive) setMaximized(value);
      });
    };
    sync();
    const unlisten = win.onResized(sync);
    return () => {
      alive = false;
      void unlisten.then((off) => {
        off();
      });
    };
  }, []);

  return (
    <header className={styles["titlebar"]} data-tauri-drag-region>
      <div className={styles["titlebar-brand"]} data-tauri-drag-region>
        <AppMark size={18} />
        <span>Mission Control</span>
      </div>
      <div className={styles["titlebar-controls"]}>
        <button
          type="button"
          className={styles["wc"]}
          aria-label="Minimize"
          onClick={() => {
            void getCurrentWindow().minimize();
          }}
        >
          <MinimizeGlyph />
        </button>
        <button
          type="button"
          className={styles["wc"]}
          aria-label={maximized ? "Restore" : "Maximize"}
          onClick={() => {
            void getCurrentWindow().toggleMaximize();
          }}
        >
          {maximized ? <RestoreGlyph /> : <MaximizeGlyph />}
        </button>
        <button
          type="button"
          className={`${styles["wc"] ?? ""} ${styles["wc-close"] ?? ""}`}
          aria-label="Close"
          onClick={() => {
            void getCurrentWindow().close();
          }}
        >
          <CloseGlyph />
        </button>
      </div>
    </header>
  );
}
