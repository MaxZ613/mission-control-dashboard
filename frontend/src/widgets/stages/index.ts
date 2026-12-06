import { defineWidget } from "../types";
import { StagesBody } from "./Stages";

export default defineWidget({
  id: "stages",
  title: "Stage progress",
  category: "projects",
  description: "Each project's stage, current step and its brief, report and review",
  // wi-k: the test-run records too, read only by a project's Copy setup prompt (one paste when both files are missing);
  // the frame follows stage-progress alone
  sources: ["stage-progress", "test-health"],
  defaultSize: { w: 4, h: 4 },
  minSize: { w: 3, h: 3 },
  privacy: "names",
  Component: StagesBody,
  meta: (data) => `${String(data.projects.length)} ${data.projects.length === 1 ? "project" : "projects"}`,
});
