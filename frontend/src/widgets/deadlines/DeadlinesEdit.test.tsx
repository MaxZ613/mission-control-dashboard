import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { TaskFields } from "@/api/deadlineActions";
import type { Deadlines } from "@/api/schemas";
import { server } from "@/test/server";
import { privateLeaks, renderWidget, TEST_NOW } from "../test-utils";
import { addDefaults, fieldsOf } from "./form";
import def from "./index";

const BASE = "http://127.0.0.1:8000";
const body = loadCapture("ok").routes["/api/deadlines"]?.body as unknown as Deadlines;
const ALPHA = body.tasks.find((t) => t.name === "Demo Secret Task Alpha");
if (ALPHA === undefined) throw new Error("fixture has no Alpha task");
const NAMES = body.tasks.map((t) => t.name);
const ALIASES = body.tasks.map((t) => t.alias);

interface Calls {
  add: TaskFields[];
  edit: { id: string; fields: TaskFields }[];
  remove: string[];
}

/** MSW handlers for the three writes; `answer` may replace the default 200/201 with the same body. */
function backend(
  answer: { add?: () => Response | Promise<Response>; edit?: () => Response; remove?: () => Response } = {},
) {
  const calls: Calls = { add: [], edit: [], remove: [] };
  server.use(
    http.post(`${BASE}/api/deadlines`, async ({ request }) => {
      calls.add.push((await request.json()) as TaskFields);
      return answer.add?.() ?? HttpResponse.json({ ...body, id: "new000000001" }, { status: 201 });
    }),
    http.put(`${BASE}/api/deadlines/:id`, async ({ request, params }) => {
      calls.edit.push({ id: String(params["id"]), fields: (await request.json()) as TaskFields });
      return answer.edit?.() ?? HttpResponse.json({ ...body, id: ALPHA?.id });
    }),
    http.delete(`${BASE}/api/deadlines/:id`, ({ params }) => {
      calls.remove.push(String(params["id"]));
      return answer.remove?.() ?? HttpResponse.json(body);
    }),
  );
  return calls;
}

const dialog = () => screen.getByRole("dialog");
const addButton = () => screen.getByRole("button", { name: "Add deadline" });
const save = () => within(dialog()).getByRole("button", { name: /^(Save|Saving…)$/ });
const box = (label: string) => within(dialog()).getByLabelText(label);

async function openMenu(user: ReturnType<typeof userEvent.setup>, label: string, item: "Edit" | "Remove") {
  await user.click(screen.getByRole("button", { name: `More actions for ${label}` }));
  await user.click(screen.getByRole("menuitem", { name: item }));
}

describe("deadlines: adding a task", () => {
  it("opens with the start now and the deadline a day later, saves the fields and closes, focus back on Add", async () => {
    const calls = backend();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(addButton());
    expect(within(dialog()).getByRole("heading", { name: "Add deadline" })).toBeInTheDocument();
    const defaults = addDefaults(TEST_NOW);
    expect(box("Start")).toHaveValue(defaults.start);
    expect(box("Deadline")).toHaveValue(defaults.deadline);
    expect(save()).toBeDisabled(); // no name yet
    await user.type(box("Name"), "  Write the report ");
    await user.type(box("Short name"), "WR");
    await user.click(save());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.add).toEqual([{ ...defaults, name: "Write the report", alias: "WR" }]);
    expect(addButton()).toHaveFocus();
  });

  it("works with the keyboard alone, and Esc discards a draft", async () => {
    const calls = backend();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    addButton().focus();
    await user.keyboard("{Enter}");
    expect(box("Name")).toHaveFocus(); // the first field takes the focus
    await user.keyboard("Draft only");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(addButton()).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(box("Name")).toHaveValue(""); // the draft was thrown away
    await user.keyboard("Typed task{Enter}"); // Enter in a box submits the form
    await waitFor(() => {
      expect(calls.add).toHaveLength(1);
    });
    expect(calls.add[0]?.name).toBe("Typed task");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("shows each field's problem inline and keeps Save disabled until it is fixed", async () => {
    const calls = backend();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(addButton());
    await user.type(box("Name"), "a|b");
    expect(box("Name")).toHaveAccessibleDescription('Name can\'t contain "|".');
    expect(box("Name")).toHaveAttribute("aria-invalid", "true");
    expect(save()).toBeDisabled();
    await user.clear(box("Name"));
    await user.type(box("Name"), "#x");
    expect(box("Name")).toHaveAccessibleDescription('Name can\'t start with "#".');
    await user.clear(box("Name"));
    await user.type(box("Name"), "Fine");
    expect(box("Name")).not.toHaveAttribute("aria-invalid");
    await user.clear(box("Deadline"));
    await user.type(box("Deadline"), addDefaults(TEST_NOW).start); // equal to the start
    expect(box("Deadline")).toHaveAccessibleDescription("The deadline must be after the start.");
    expect(save()).toBeDisabled();
    await user.clear(box("Start"));
    expect(box("Start")).toHaveAccessibleDescription("Enter a start date and time.");
    await user.click(save());
    expect(calls.add).toEqual([]);
  });

  it("shows the server's refusal inline, keeps the draft and lets the user try again", async () => {
    let fail = true;
    const calls = backend({
      add: () =>
        fail
          ? HttpResponse.json(
              { detail: { message: "invalid task", error: "invalid deadline" } },
              { status: 422 },
            )
          : HttpResponse.json({ ...body, id: "x" }, { status: 201 }),
    });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(addButton());
    await user.type(box("Name"), "Retry me");
    await user.click(save());
    expect(await within(dialog()).findByRole("alert")).toHaveTextContent(
      "The deadline was refused (invalid deadline).",
    );
    expect(box("Name")).toHaveValue("Retry me");
    fail = false;
    await user.click(save());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.add).toHaveLength(2);
  });

  it("can't be closed while saving: Esc does nothing and Save says Saving…", async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    backend({
      add: async () => {
        await held;
        return HttpResponse.json(
          { detail: { message: "deadlines not writable", error: "backup failed" } },
          { status: 503 },
        );
      },
    });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(addButton());
    await user.type(box("Name"), "Held");
    await user.click(save());
    expect(save()).toHaveTextContent("Saving…");
    expect(within(dialog()).getByRole("button", { name: "Cancel" })).toBeDisabled();
    await user.keyboard("{Escape}");
    expect(dialog()).toBeInTheDocument();
    release();
    expect(await within(dialog()).findByRole("alert")).toHaveTextContent(
      "Couldn't save the deadline: deadlines not writable (backup failed).",
    );
  });

  it("is offered with no file and with no tasks", () => {
    const first = renderWidget(def, { state: "ok", data: { ...body, file_found: false, tasks: [] } });
    expect(screen.getByText("No deadlines.txt found")).toBeInTheDocument();
    expect(addButton()).toBeInTheDocument();
    first.unmount();
    renderWidget(def, { state: "ok", data: { ...body, tasks: [] } });
    expect(addButton()).toBeInTheDocument();
  });
});

describe("deadlines: editing a task", () => {
  it("opens from the row's menu with the task's fields; Save waits for a change, then sends it", async () => {
    const calls = backend();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await openMenu(user, "Demo Secret Task Alpha", "Edit");
    expect(within(dialog()).getByRole("heading", { name: "Edit deadline" })).toBeInTheDocument();
    const initial = fieldsOf(ALPHA);
    expect(box("Name")).toHaveValue(initial.name);
    expect(box("Short name")).toHaveValue(initial.alias);
    expect(box("Start")).toHaveValue(initial.start);
    expect(save()).toBeDisabled(); // unchanged
    expect(within(dialog()).queryByRole("button", { name: "Show values" })).not.toBeInTheDocument(); // privacy off
    await user.type(box("Name"), " v2");
    await user.click(save());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.edit).toEqual([{ id: ALPHA.id, fields: { ...initial, name: `${initial.name} v2` } }]);
    expect(screen.getByRole("button", { name: "More actions for Demo Secret Task Alpha" })).toHaveFocus();
  });

  it("says where to edit a task whose line is not UTF-8 (the backend's 409 encoding) and keeps the dialog open", async () => {
    const calls = backend({
      edit: () =>
        HttpResponse.json(
          { detail: { message: "task line is not UTF-8", error: "encoding" } },
          { status: 409 },
        ),
    });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await openMenu(user, "Demo Secret Task Alpha", "Edit");
    await user.type(box("Short name"), "X");
    await user.click(save());
    expect(await within(dialog()).findByRole("alert")).toHaveTextContent(
      "This task can't be edited here; edit it in deadlines.txt.",
    );
    expect(calls.edit).toHaveLength(1);
    expect(save()).toBeEnabled(); // the draft is kept
  });

  it("at semi and full hides the current names until Show values, and shows what the user types", async () => {
    backend();
    renderWidget(def, { state: "ok", data: body }, "semi");
    const user = userEvent.setup();
    await openMenu(user, "DemoAlias-A", "Edit");
    expect(box("Name")).toHaveValue("");
    expect(box("Short name")).toHaveValue("");
    expect(privateLeaks(NAMES)).toEqual([]);
    expect(save()).toBeDisabled();
    await user.type(box("Short name"), "Mine");
    expect(box("Short name")).toHaveValue("Mine"); // typed text replaces the hidden value and is shown
    await user.click(within(dialog()).getByRole("button", { name: "Show values" }));
    expect(box("Name")).toHaveValue(ALPHA.name);
    expect(box("Short name")).toHaveValue("Mine");
    await user.click(within(dialog()).getByRole("button", { name: "Hide values" }));
    expect(box("Name")).toHaveValue("");
  });

  it("names the menu by the masked label at semi and full, and leaks nothing with the menu and dialogs open", async () => {
    backend();
    const semi = renderWidget(def, { state: "ok", data: body }, "semi");
    const user = userEvent.setup();
    expect(screen.getByRole("button", { name: "More actions for DemoAlias-A" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "More actions for DemoAlias-A" }));
    expect(privateLeaks(NAMES)).toEqual([]);
    await user.click(screen.getByRole("menuitem", { name: "Remove" }));
    expect(privateLeaks(NAMES)).toEqual([]);
    semi.unmount();
    renderWidget(def, { state: "ok", data: body }, "full");
    const labels = screen
      .getAllByRole("button", { name: /^More actions for / })
      .map((b) => b.getAttribute("aria-label"));
    expect(labels).toEqual(labels.map((_, i) => `More actions for task ${String(i + 1)}`));
    await openMenu(user, "task 1", "Edit");
    expect(privateLeaks([...NAMES, ...ALIASES])).toEqual([]);
  });
});

describe("deadlines: removing a task", () => {
  it("asks first; Cancel sends nothing, Remove sends the DELETE and closes", async () => {
    const calls = backend();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await openMenu(user, "Demo Secret Task Alpha", "Remove");
    expect(within(dialog()).getByRole("heading", { name: "Remove this deadline?" })).toBeInTheDocument();
    expect(dialog()).toHaveTextContent("It isn't archived; a backup of the file is kept.");
    expect(dialog()).toHaveTextContent("Demo Secret Task Alpha");
    await user.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(calls.remove).toEqual([]);
    expect(screen.getByRole("button", { name: "More actions for Demo Secret Task Alpha" })).toHaveFocus();
    await openMenu(user, "Demo Secret Task Alpha", "Remove");
    await user.click(within(dialog()).getByRole("button", { name: "Remove" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.remove).toEqual([ALPHA.id]);
    expect(screen.queryByRole("button", { name: /^Undo/ })).not.toBeInTheDocument(); // no Undo: the backup is the net
  });

  it("shows a failed remove inline and keeps the dialog open", async () => {
    backend({
      remove: () => HttpResponse.json({ detail: { message: "unknown task", error: null } }, { status: 404 }),
    });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await openMenu(user, "Demo Secret Task Alpha", "Remove");
    await user.click(within(dialog()).getByRole("button", { name: "Remove" }));
    expect(await within(dialog()).findByRole("alert")).toHaveTextContent(
      "Couldn't remove the deadline: unknown task.",
    );
    expect(within(dialog()).getByRole("button", { name: "Remove" })).toBeEnabled();
  });
});
