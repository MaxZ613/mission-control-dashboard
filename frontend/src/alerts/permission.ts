import { create } from "zustand";
import type { Notifier, Permission } from "./notifier";

/*
 * A4: the notification permission as the app last saw it, shared by the toast hook (which only reads it) and Settings →
 * Notifications (the only place that asks, when the user turns notifications on). null: not read yet.
 */

export const usePermission = create<{ state: Permission | null }>()(() => ({ state: null }));

export async function readPermission(notifier: Notifier): Promise<Permission> {
  const state = await notifier.permission();
  usePermission.setState({ state });
  return state;
}

export async function askPermission(notifier: Notifier): Promise<Permission> {
  const state = await notifier.request();
  usePermission.setState({ state });
  return state;
}
