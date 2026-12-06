import { StreamDebug } from "@/api/StreamDebug";
import { Shell } from "@/shell";

function showStreamDebug(): boolean {
  return import.meta.env.DEV && new URLSearchParams(window.location.search).get("debug") === "stream";
}

/** The app: the shell, plus the development-only stream read-out (`?debug=stream`) that the e2e specs use. */
export function App() {
  return (
    <>
      <Shell />
      {showStreamDebug() && <StreamDebug />}
    </>
  );
}
