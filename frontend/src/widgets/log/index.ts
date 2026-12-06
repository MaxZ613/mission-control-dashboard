import { defineWidget } from "../types";
import { LogBody } from "./Log";

export default defineWidget({
  id: "log",
  title: "Pipeline log",
  category: "projects",
  description: "The latest lines of the pipeline log",
  sources: ["pipeline-log"],
  defaultSize: { w: 12, h: 4 },
  minSize: { w: 4, h: 2 },
  privacy: "names",
  Component: LogBody,
  meta: (data) =>
    `${String(data.entries.length)} / ${String(data.max_buffer)}${data.truncated ? " (truncated)" : ""}`,
});
