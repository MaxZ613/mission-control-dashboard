import { Button, Card } from "@/ui";
import styles from "./BackendError.module.css";

/** Shown when the backend base could not be resolved (the sidecar failed to start, or a refused address). */
export function BackendError({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <main className={styles["screen"]}>
      <Card as="div" role="alert" className={styles["card"] ?? ""}>
        <h1 className={styles["title"]}>Backend could not start</h1>
        <p className={styles["message"]}>{message}</p>
        <Button variant="primary" onClick={onRetry}>
          Retry
        </Button>
      </Card>
    </main>
  );
}
