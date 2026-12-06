import type { ReactNode } from "react";
import styles from "@/api/BackendError.module.css";
import { Button, Card } from "@/ui";
import { ErrorBoundary } from "./ErrorBoundary";

function reloadPage(): void {
  window.location.reload();
}

/** The last-resort screen: a fixed sentence, the error's name and a Reload button. Never the message or the stack. */
export function AppCrash({ errorName, onReload = reloadPage }: { errorName: string; onReload?: () => void }) {
  return (
    <main className={styles["screen"]}>
      <Card as="div" role="alert" className={styles["card"] ?? ""}>
        <h1 className={styles["title"]}>Something went wrong</h1>
        <p className={styles["message"]}>
          The app hit an unexpected error ({errorName}). Reloading usually fixes it.
        </p>
        <Button variant="primary" onClick={onReload}>
          Reload
        </Button>
      </Card>
    </main>
  );
}

/** Around the whole app (main.tsx): a throw anywhere that no inner boundary caught shows `AppCrash`. */
export function AppErrorBoundary({ children, onReload }: { children: ReactNode; onReload?: () => void }) {
  return (
    <ErrorBoundary
      label="The app"
      fallback={(errorName) =>
        onReload ? <AppCrash errorName={errorName} onReload={onReload} /> : <AppCrash errorName={errorName} />
      }
    >
      {children}
    </ErrorBoundary>
  );
}
