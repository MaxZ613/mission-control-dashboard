import { defineWidget } from "../types";
import { ExampleBody } from "./Example";

/**
 * A test-only widget that proves the pattern (see ../AUTHORING.md). The registry never loads it in the app: its folder
 * name is `__example__`, which the glob in registry.ts excludes. Its id equals its folder, like every widget's.
 */
export default defineWidget({
  id: "__example__",
  title: "Example",
  category: "markets-news",
  sources: ["finance"],
  defaultSize: { w: 4, h: 2 },
  minSize: { w: 3, h: 1 },
  privacy: "names+amounts",
  Component: ExampleBody,
  meta: (data) => `${String(Object.keys(data.tickers).length)} symbols`,
});
