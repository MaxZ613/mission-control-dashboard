import { defineWidget } from "../types";
import { NewsBody } from "./News";

export default defineWidget({
  id: "news",
  title: "World news",
  category: "markets-news",
  description: "A scrolling strip of world headlines",
  sources: ["news"],
  defaultSize: { w: 12, h: 2 },
  minSize: { w: 6, h: 1 },
  privacy: "none",
  Component: NewsBody,
});
