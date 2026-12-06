import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The conventions doc's absolute path in this checkout, baked into the setup prompt at build time (setupPrompt.ts), so
// the prompt names wherever the repo is, not one fixed account's folder.
const conventionsDoc = fileURLToPath(new URL("../docs/dashboard-conventions.md", import.meta.url));

// Plan §10: branches >= 90 for src/api, src/layout, src/settings, src/lib and the Panel; lines >= 80 overall and for the
// widgets. Vitest applies a glob threshold only to files that match it.
export default defineConfig({
  plugins: [react()],
  define: { __MC_CONVENTIONS_DOC__: JSON.stringify(conventionsDoc) },
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  test: {
    environment: "jsdom",
    unstubEnvs: true,
    setupFiles: ["src/test/setup.ts"],
    reporters: ["default", "./test-reporters/vitest-record.ts"], // wi-d: the default output, plus the test-run record (prints nothing)
    include: ["src/**/*.test.{ts,tsx}", "scripts/**/*.test.{ts,mjs}"],
    coverage: {
      provider: "v8",
      include: ["src/**/*.{ts,tsx}"],
      exclude: [
        "src/**/*.test.{ts,tsx}",
        "src/test/**",
        "src/main.tsx",
        "src/vite-env.d.ts",
        "src/dev/gallery.tsx",
      ],
      reporter: ["text-summary", "html"],
      thresholds: {
        lines: 80,
        "src/api/**": { branches: 90 },
        "src/layout/**": { branches: 90 },
        "src/settings/**": { branches: 90 },
        "src/lib/**": { branches: 90 },
        "src/widgets/Panel.tsx": { branches: 90 },
        "src/widgets/**": { lines: 80 },
      },
    },
  },
});
