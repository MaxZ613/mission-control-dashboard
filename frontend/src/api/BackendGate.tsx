import { useCallback, useEffect, useState, type ReactNode } from "react";
import { BackendError } from "@/api/BackendError";
import { initApiBase } from "@/api/base";

type Phase = { kind: "starting" } | { kind: "ready" } | { kind: "failed"; message: string };

/** Awaits `init` (default `initApiBase`) before rendering its children; on failure shows the error with a Retry button. */
export function BackendGate({
  init = initApiBase,
  children,
}: {
  init?: () => Promise<void>;
  children: ReactNode;
}) {
  const [phase, setPhase] = useState<Phase>({ kind: "starting" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    init().then(
      () => {
        if (!cancelled) setPhase({ kind: "ready" });
      },
      (error: unknown) => {
        if (!cancelled)
          setPhase({ kind: "failed", message: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [init, attempt]);

  const retry = useCallback(() => {
    setPhase({ kind: "starting" });
    setAttempt((n) => n + 1);
  }, []);

  if (phase.kind === "ready") return <>{children}</>;
  if (phase.kind === "failed") return <BackendError message={phase.message} onRetry={retry} />;
  return null;
}
