import { defineWidget } from "../types";
import { TestsBody } from "./Tests";

export default defineWidget({
  id: "tests",
  title: "Build and test health",
  category: "projects",
  description: "The last test runs of your projects: passed, failed, flaky or cut short",
  // wi-k: the stage progress too, read only by a project's Copy setup prompt (one paste when both files are missing);
  // the frame follows test-health alone
  sources: ["test-health", "stage-progress"],
  defaultSize: { w: 6, h: 5 },
  minSize: { w: 3, h: 3 },
  privacy: "names",
  Component: TestsBody,
  meta: (data) => `${String(data.projects.length)} ${data.projects.length === 1 ? "project" : "projects"}`,
});
