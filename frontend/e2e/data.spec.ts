import path from "node:path";
import { expect, test, type Locator } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { shotsDir } from "./helpers/shots";

// The page runs against Vite and the demo server that playwright.config.ts starts (slot ports from the environment).
test.describe.configure({ mode: "serial" });

const p = ports();
const STREAM_URL = /\/api\/stream$/;

/** The newest version the read-out shows for `key`, or null while it shows none. */
async function version(readout: Locator, key: string): Promise<number | null> {
  const text = (await readout.textContent()) ?? "";
  const match = new RegExp(`^${key} v(\\d+) ok$`, "m").exec(text);
  return match?.[1] === undefined ? null : Number(match[1]);
}

test("the page opens /api/stream from the dev origin and system events arrive at about 1 Hz", async ({
  page,
}) => {
  const streamResponse = page.waitForResponse(STREAM_URL);
  await page.goto("/?debug=stream");
  const response = await streamResponse;
  // The Origin / Sec-Fetch guard let it through, and CORS names the page's origin.
  expect(response.status()).toBe(200);
  expect(response.headers()["access-control-allow-origin"]).toBe(`http://localhost:${String(p.vitePort)}`);
  expect(response.headers()["content-type"]).toContain("text/event-stream");

  const readout = page.getByTestId("stream-debug");
  await expect(readout).toContainText("stream open");
  await expect.poll(() => version(readout, "system")).not.toBeNull();
  const first = (await version(readout, "system")) ?? 0;
  await expect.poll(() => version(readout, "system"), { timeout: 10_000 }).toBeGreaterThanOrEqual(first + 3);
  for (const key of ["weather", "finance", "hn", "news"]) {
    await expect.poll(() => version(readout, key), { timeout: 10_000 }).not.toBeNull();
  }
  await page.screenshot({ path: path.join(shotsDir("fe1-03"), "stream-debug.png") });
});
