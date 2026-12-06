import type { QueryClient } from "@tanstack/react-query";
import { deleteJson, postJson, putJson } from "@/api/client";
import { deadlinesSchema, type Deadlines } from "@/api/schemas";

/** `POST /api/deadlines/<id>/complete` or `.../uncomplete`. The id is a hash the backend made, but is still encoded. */
export function markPath(id: string, completed: boolean): string {
  return `/api/deadlines/${encodeURIComponent(id)}/${completed ? "complete" : "uncomplete"}`;
}

/** `/api/deadlines/<id>`: the task an edit (`PUT`) or a remove (`DELETE`) is about. */
export function taskPath(id: string): string {
  return `/api/deadlines/${encodeURIComponent(id)}`;
}

/**
 * The four fields of an add or an edit, as the backend takes them: dates as `YYYY-MM-DDTHH:MM` in local time (what an
 * `<input type="datetime-local">` gives). The backend validates them again and is the authority.
 */
export interface TaskFields {
  name: string;
  alias: string;
  start: string;
  deadline: string;
}

/**
 * Puts a write's answer, the fresh deadlines body, into the polled `deadlines` query at once, so the list matches the
 * file without waiting for the next poll. A poll already in flight is cancelled first: it could carry the old file.
 */
async function apply(client: QueryClient, body: Deadlines): Promise<Deadlines> {
  await client.cancelQueries({ queryKey: ["deadlines"] });
  client.setQueryData(["deadlines"], body);
  return body;
}

/**
 * Marks a task complete (or, with `completed` false, undoes it) in `deadlines.txt` through the backend, then puts the
 * answer into the `deadlines` query. Rejects with an `ApiError` when the call fails; the query is then left alone.
 */
export async function markTask(client: QueryClient, id: string, completed: boolean): Promise<Deadlines> {
  return apply(client, await postJson(markPath(id, completed), deadlinesSchema));
}

/** Adds a task (`POST /api/deadlines`). The answer carries the new task's `id`. Same cache rule as `markTask`. */
export async function addTask(client: QueryClient, fields: TaskFields): Promise<Deadlines> {
  return apply(client, await postJson("/api/deadlines", deadlinesSchema, { body: fields }));
}

/** Edits a task (`PUT /api/deadlines/<id>`). The answer's `id` is the task's new id (it hashes the fields). */
export async function editTask(client: QueryClient, id: string, fields: TaskFields): Promise<Deadlines> {
  return apply(client, await putJson(taskPath(id), deadlinesSchema, { body: fields }));
}

/** Removes a task (`DELETE /api/deadlines/<id>`); it is not archived (the backend keeps a backup of the file). */
export async function removeTask(client: QueryClient, id: string): Promise<Deadlines> {
  return apply(client, await deleteJson(taskPath(id), deadlinesSchema));
}
