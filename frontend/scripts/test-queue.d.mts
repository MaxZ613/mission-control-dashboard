export const ENV_OFF: string;
export const ENV_SLOT: string;
export const VERIFY_CORES: number;
export const SERVER_CORES: number;
export const CONFIG_WORKERS: number;
export function isHeavyPlaywright(argv: string[]): boolean;
export function playwrightWorkers(argv: string[], configured?: number, cpus?: number): number;
export function playwrightCores(argv: string[], configured?: number, cpus?: number): number;
export function parseQueuedArgs(args: string[]): {
  cores: number | undefined;
  label: string | undefined;
  command: string[];
};
export function acquireArgs(label: string, pid: number, cores: number | undefined): string[];
export function lowerPriority(env?: NodeJS.ProcessEnv): boolean;
export function takeSlot(
  label: string,
  options?: { env?: NodeJS.ProcessEnv; pid?: number; cores?: number },
): boolean;
