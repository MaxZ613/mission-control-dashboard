import { Component, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  /** Names the part in the one log line ("Title bar crashed: TypeError"). */
  label: string;
  /** What to show instead of the children; it gets the error's `name` (never its message). */
  fallback: (errorName: string) => ReactNode;
  /** Called once after the error is caught, with the error's `name`. */
  onCaught?: (errorName: string) => void;
}

/** The error's `name` ("TypeError"), or "Error" for anything that is not an Error. Never the message: it may hold data. */
function nameOf(error: unknown): string {
  return error instanceof Error && error.name !== "" ? error.name : "Error";
}

/**
 * Catches a throw while rendering (or in an effect of) its children and shows `fallback` instead. It logs one
 * `console.error` naming the part and the error's name only, and shows nothing of the message or stack.
 * A widget has its own boundary in `Panel`; this one is for the app chrome and the whole app.
 */
export class ErrorBoundary extends Component<Props, { errorName: string | null }> {
  override state: { errorName: string | null } = { errorName: null };

  static getDerivedStateFromError(error: unknown): { errorName: string } {
    return { errorName: nameOf(error) };
  }

  override componentDidCatch(error: unknown): void {
    const name = nameOf(error);
    console.error(`${this.props.label} crashed: ${name}`);
    this.props.onCaught?.(name);
  }

  override render(): ReactNode {
    return this.state.errorName === null ? this.props.children : this.props.fallback(this.state.errorName);
  }
}
