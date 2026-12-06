/// <reference types="vite/client" />

/** The conventions doc's absolute path in this checkout (vite.config.ts and vitest.config.ts `define`). */
declare const __MC_CONVENTIONS_DOC__: string;

interface ImportMetaEnv {
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
