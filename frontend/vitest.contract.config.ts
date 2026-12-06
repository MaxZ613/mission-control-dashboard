import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// The live contract test (`pnpm contract`): the real demo server, no jsdom, no MSW, not part of `verify`.
export default defineConfig({
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  test: {
    environment: "node",
    include: ["e2e/live.contract.ts"],
    testTimeout: 60_000,
    hookTimeout: 60_000,
  },
});
