import type { ChildProcess } from "node:child_process";

export function freePort(): Promise<number>;
export function pidAlive(pid: number): boolean;
export interface DemoProcess {
  child: ChildProcess;
  pid: number;
  port: number;
  base: string;
  stop(): Promise<boolean>;
}
export function startDemo(options?: {
  scenario?: string;
  port?: number;
  devPort?: number;
}): Promise<DemoProcess>;
