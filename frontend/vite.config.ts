import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The conventions doc's absolute path in this checkout, baked into the setup prompt at build time (setupPrompt.ts), so
// the prompt names wherever the repo is, not one fixed account's folder.
const conventionsDoc = fileURLToPath(new URL("../docs/dashboard-conventions.md", import.meta.url));

// strictPort: a silent move to the next port would make every API call fail the backend's Origin check (plan §7).
export default defineConfig({
  plugins: [react()],
  define: { __MC_CONVENTIONS_DOC__: JSON.stringify(conventionsDoc) },
  clearScreen: false,
  // Fonts must stay files: the CSP has font-src 'self', which blocks data: URIs (Vite inlines files under 4 KB).
  build: { assetsInlineLimit: (file) => (/.woff2?$/.test(file) ? false : undefined) },
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  server: {
    host: "127.0.0.1",
    port: Number(process.env["VITE_PORT"] ?? 5173),
    strictPort: true,
  },
});
