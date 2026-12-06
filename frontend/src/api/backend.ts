import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";

export type BackendStatus = "starting" | "running" | "exited";

/** Payload of the `backend-exited` event emitted by the sidecar supervisor (step S). */
export interface BackendExited {
  code: number | null;
}

/** The `backend_status` command. In a browser there is no sidecar: the backend is whatever `VITE_API_BASE` points at. */
export async function backendStatus(): Promise<BackendStatus> {
  if (!isTauri()) return "running";
  return invoke<BackendStatus>("backend_status");
}

/** The `restart_backend` command; resolves to the new base URL. Rejects outside Tauri. */
export async function restartBackend(): Promise<string> {
  if (!isTauri()) throw new Error("The backend can only be restarted inside the Tauri app.");
  return invoke<string>("restart_backend");
}

/** Listens for the `backend-exited` event. Outside Tauri nothing can exit, so it returns a no-op unlisten. */
export async function onBackendExited(callback: (payload: BackendExited) => void): Promise<UnlistenFn> {
  if (!isTauri()) return () => undefined;
  return listen<BackendExited>("backend-exited", (event) => {
    callback(event.payload);
  });
}
