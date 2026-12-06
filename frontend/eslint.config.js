import js from "@eslint/js";
import { defineConfig, globalIgnores } from "eslint/config";
import jsxA11y from "eslint-plugin-jsx-a11y";
import reactHooks from "eslint-plugin-react-hooks";
import tseslint from "typescript-eslint";

const nodeGlobals = Object.fromEntries(
  ["process", "console", "URL", "setTimeout", "clearTimeout", "Buffer"].map((name) => [name, "readonly"]),
);

export default defineConfig([
  globalIgnores([
    "dist",
    "coverage",
    "test-results",
    "playwright-report",
    "src-tauri/target",
    "src-tauri/gen",
  ]),
  {
    files: ["**/*.{ts,tsx,mts}"],
    extends: [
      js.configs.recommended,
      tseslint.configs.strictTypeChecked,
      reactHooks.configs.flat.recommended,
      jsxA11y.flatConfigs.recommended,
    ],
    languageOptions: { parserOptions: { projectService: true, tsconfigRootDir: import.meta.dirname } },
    rules: {
      "@typescript-eslint/no-explicit-any": "error",
      "no-console": ["error", { allow: ["warn", "error"] }],
    },
  },
  {
    // Plain Node scripts: JS recommended rules; console output is their interface.
    files: ["**/*.{js,mjs}"],
    extends: [js.configs.recommended],
    languageOptions: { globals: nodeGlobals },
    rules: { "no-console": "off" },
  },
  {
    files: ["src/test/**/*.ts", "**/*.test.{ts,tsx}", "*.config.ts", "e2e/**"],
    rules: { "no-console": "off" },
  },
]);
