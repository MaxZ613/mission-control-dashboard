import { defineWidget } from "../types";
import { SystemBody } from "./System";

export default defineWidget({
  id: "system",
  title: "System",
  category: "system",
  description: "CPU, memory, disk and network at a glance",
  sources: ["system"],
  defaultSize: { w: 5, h: 4 },
  minSize: { w: 3, h: 3 },
  privacy: "none",
  Component: SystemBody,
});
