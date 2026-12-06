import type { JobRequest } from "./api";
import { requestValuesText } from "./model";

/** C1b: a job request's row says the values the agent asked for (" · minutes 30"; a commit by its short id). */
export function JobRequestValues({ request }: { request: JobRequest }) {
  const text = requestValuesText(request.params ?? {});
  return text === "" ? null : <span data-job-request-values=""> · {text}</span>;
}
