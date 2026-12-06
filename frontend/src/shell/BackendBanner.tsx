import { isTauri } from "@tauri-apps/api/core";
import { useState } from "react";
import { useRebase } from "@/api/AppData";
import { restartBackend } from "@/api/backend";
import { useBackend } from "@/api/useSource";
import { Button } from "@/ui";
import { WarnIcon } from "./icons";
import styles from "./shell.module.css";

/**
 * Across the top while the backend is down. In the Tauri app it offers Restart (the sidecar restarts and the app moves
 * to its new URL with `rebase`); in a browser there is no sidecar to restart, so it says how to start the server.
 */
export function BackendBanner() {
  const { state } = useBackend();
  const rebase = useRebase();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  // A restart error belongs to one outage: forget it when the backend is back (adjusting state during render).
  const [seen, setSeen] = useState(state);
  if (seen !== state) {
    setSeen(state);
    if (state !== "down") setFailure(null);
  }

  if (state !== "down") return null;

  const restart = () => {
    setBusy(true);
    setFailure(null);
    restartBackend().then(
      (url) => {
        try {
          rebase(url);
        } catch (error: unknown) {
          setFailure(error instanceof Error ? error.message : "The new backend address was refused.");
        }
        setBusy(false);
      },
      (error: unknown) => {
        setFailure(typeof error === "string" ? error : "The backend could not be restarted.");
        setBusy(false);
      },
    );
  };

  return (
    <div role="alert" className={styles["banner"]}>
      <WarnIcon />
      <div className={styles["banner-text"]}>
        <strong>Backend unreachable</strong>
        {isTauri() ? (
          <span>The data service stopped answering.</span>
        ) : (
          <span>Start the server (python server.py) and this page will reconnect by itself.</span>
        )}
        {failure !== null && <span>{failure}</span>}
      </div>
      {isTauri() && (
        <Button variant="primary" disabled={busy} onClick={restart}>
          Restart
        </Button>
      )}
    </div>
  );
}
