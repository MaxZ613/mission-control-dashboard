export const frontendDir: string;
export const repoRoot: string;
export interface Ports {
  vitePort: number;
  demoPort: number;
}
export function ports(env?: NodeJS.ProcessEnv): Ports;
export function gitCommonCheckout(root?: string): string | null;
export interface PythonLocation {
  path: string;
  source: "DASHBOARD_PYTHON" | "repo .venv" | "main checkout .venv";
}
export function findPython(options?: {
  env?: NodeJS.ProcessEnv;
  root?: string;
  exists?: (path: string) => boolean;
  commonCheckout?: (root: string) => string | null;
  platform?: NodeJS.Platform;
}): PythonLocation;
export function demoServerEnv(p: Ports, base?: NodeJS.ProcessEnv): NodeJS.ProcessEnv;
export function viteEnv(p: Ports, base?: NodeJS.ProcessEnv): NodeJS.ProcessEnv;
export function killTree(pid: number | undefined): void;
