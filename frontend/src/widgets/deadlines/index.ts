import { defineWidget } from "../types";
import { DeadlinesBody } from "./Deadlines";

export default defineWidget({
  id: "deadlines",
  title: "Deadlines",
  category: "projects",
  description: "Your tasks and what is due next",
  sources: ["deadlines"],
  defaultSize: { w: 3, h: 6 },
  minSize: { w: 2, h: 3 },
  privacy: "names",
  Component: DeadlinesBody,
  meta: (data) => `${String(data.tasks.filter((task) => !task.completed).length)} open`,
});
