import { defineWidget } from "../types";
import { GitWidgetBody } from "./Git";

export default defineWidget({
  id: "git",
  title: "Git and projects",
  category: "projects",
  description: "Branch, uncommitted changes and open PRs for each approved project",
  sources: ["git"],
  defaultSize: { w: 6, h: 6 },
  minSize: { w: 3, h: 4 },
  privacy: "names",
  Component: GitWidgetBody,
  meta: (data) => {
    const n = data.projects.length;
    return n === 0 ? "no projects" : `${String(n)} ${n === 1 ? "project" : "projects"}`;
  },
});
