import { defineWidget } from "../types";
import { HnBody } from "./Hn";

export default defineWidget({
  id: "hn",
  title: "Hacker News",
  category: "markets-news",
  description: "Top stories from Hacker News",
  sources: ["hn"],
  defaultSize: { w: 4, h: 6 },
  minSize: { w: 3, h: 3 },
  privacy: "none",
  Component: HnBody,
  meta: (data) => `top ${String(data.stories.length)}`,
});
