import * as Dialog from "@radix-ui/react-dialog";
import { useQuery } from "@tanstack/react-query";
import { useId, useRef, useState, type SyntheticEvent } from "react";
import {
  fetchLaunchOptions,
  LAUNCH_OPTIONS_KEY,
  prepareLaunch,
  type LaunchRequest,
  type LaunchSettings,
  type LaunchTemplate,
  type NextStep,
  type Prepared,
} from "@/api/agents";
import { useSettings } from "@/settings";
import { Button } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import shellStyles from "@/shell/shell.module.css";
import { LaunchDialog, launchProblem, useCloseFocus } from "./LaunchDialog";

/*
 * B8a M4: the launch dialog. A new pipeline (or any template that starts on its own): the template from the template
 * ref, the brief (picked from the brief NAMES at the base commit, privacy off only; typed otherwise), the dev-server
 * slot and the model. "Next step" on a finished pipeline launch opens it pre-filled with the next template and the launch
 * it follows: the launcher carries the params over and derives the pipeline, the step and the fix round. Either way the
 * next screen is the launch summary and Windows Hello: nothing launches from here, and nothing launches on its own.
 */

export const NEXT_TITLES: Record<NonNullable<NextStep>["template_id"], string> = {
  "second-reviewer": "Second review",
  "fix-round": "Fix round",
  "stage-end-checks": "Stage-end checks",
};

/** Templates a new launch may start from: a pipeline's first step, or a template outside any pipeline. */
export function startable(templates: LaunchTemplate[]): LaunchTemplate[] {
  return templates.filter((t) => t.step === null || t.step === "implementer");
}

export function PipelineDialog({
  settings,
  presence,
  next,
  repo: fixedRepo,
  onClose,
  onStarted,
  fallbackFocus,
}: {
  settings: LaunchSettings;
  presence: boolean;
  /** "Next step": the template and the launch it follows (the repo is that launch's) */
  next?: NonNullable<NextStep>;
  repo?: string;
  onClose: () => void;
  onStarted: () => void;
  /** b9b review R10: where the focus goes when the dialog closes and its opener is gone (useCloseFocus) */
  fallbackFocus?: () => HTMLElement | null;
}) {
  const id = useId();
  const closeFocus = useCloseFocus(fallbackFocus);
  // the approval step's own opener is this dialog's Prepare button, gone once it shows: it falls back only after a
  // start (a Cancel goes back to the choices, which take the focus themselves)
  const started = useRef(false); // (a ref: the parent unmounts this dialog in the same tick as the start)
  const privacy = useSettings((s) => s.privacy);
  const [repo, setRepo] = useState(fixedRepo ?? settings.repos[0]?.id ?? "");
  const options = useQuery({
    queryKey: [LAUNCH_OPTIONS_KEY, repo, privacy],
    queryFn: () => fetchLaunchOptions(repo, privacy),
    enabled: repo !== "",
    retry: false,
    staleTime: 30_000,
  });
  const templates = options.data?.templates ?? [];
  const choices =
    next === undefined ? startable(templates) : templates.filter((t) => t.id === next.template_id);
  const [templateId, setTemplateId] = useState<string>(next?.template_id ?? "");
  const template = choices.find((t) => t.id === templateId) ?? choices[0];
  const [brief, setBrief] = useState("");
  const [slot, setSlot] = useState("1");
  const [model, setModel] = useState("");
  const chosenModel =
    template !== undefined && template.models.includes(model) ? model : (template?.models[0] ?? "");
  const script = template?.kind === "script"; // B8b: the stage-end checks run commands, no model
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  // a later step carries the implementer's params: it asks for none
  const needs = next === undefined ? (template?.params ?? []) : [];
  const briefs = options.data?.briefs ?? null;
  const chosenBrief = briefs !== null && !briefs.includes(brief) ? (briefs[0] ?? "") : brief;
  const slotN = Number(slot);
  const slotOk = Number.isInteger(slotN) && slotN >= 1 && slotN <= 9;
  const briefOk =
    /^docs\/briefs\/[A-Za-z0-9_][A-Za-z0-9_./-]{0,180}\.md$/.test(chosenBrief) && !chosenBrief.includes("..");
  const ready =
    template !== undefined &&
    (script || chosenModel !== "") &&
    (!needs.includes("slot") || slotOk) &&
    (!needs.includes("brief_path") || briefOk);

  const prepare = async (event: SyntheticEvent) => {
    event.preventDefault();
    if (template === undefined || !ready) return;
    setBusy(true);
    setProblem(null);
    const params: LaunchRequest["params"] = {};
    if (needs.includes("brief_path")) params["brief_path"] = chosenBrief;
    if (needs.includes("slot")) params["slot"] = slotN;
    try {
      setPrepared(
        await prepareLaunch({
          template_id: template.id,
          repo,
          ...(script ? {} : { model: chosenModel }),
          params,
          privacy,
          ...(next === undefined ? {} : { parent_launch: next.parent_launch }),
        }),
      );
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The launch could not be prepared."));
    } finally {
      setBusy(false);
    }
  };

  if (prepared !== null)
    return (
      <LaunchDialog
        title={
          next === undefined
            ? `Launch ${template?.title ?? "this template"}?`
            : `Launch the ${NEXT_TITLES[next.template_id].toLowerCase()}?`
        }
        prepared={prepared}
        presence={presence && prepared.presence}
        onClose={() => {
          setPrepared(null); // back to the choices (nothing was started)
        }}
        onStarted={() => {
          started.current = true;
          onStarted();
        }}
        fallbackFocus={() => (started.current ? (fallbackFocus?.() ?? null) : null)}
      />
    );

  const title = next === undefined ? "New launch" : `Next step: ${NEXT_TITLES[next.template_id]}`;
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content
          className={`${dialogStyles["dialog"] ?? ""} ${launchStyles["wideDialog"] ?? ""}`}
          onCloseAutoFocus={closeFocus.onCloseAutoFocus}
        >
          <Dialog.Title className={dialogStyles["dialogTitle"]}>{title}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            {next === undefined
              ? "Choose what to launch. The next screen shows exactly what Windows Hello is asked to approve."
              : "It follows the finished launch and keeps its brief and slot. The next screen shows the summary for Windows Hello."}
          </Dialog.Description>
          <form className={launchStyles["block"]} onSubmit={(e) => void prepare(e)} noValidate>
            <div className={launchStyles["fields"]}>
              {fixedRepo === undefined && settings.repos.length > 1 && (
                <label className={launchStyles["field"]}>
                  Repo
                  <select
                    className={launchStyles["input"]}
                    value={repo}
                    onChange={(e) => {
                      setRepo(e.target.value);
                    }}
                  >
                    {settings.repos.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.name ?? r.id}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <label className={launchStyles["field"]}>
                Template
                <select
                  className={launchStyles["input"]}
                  value={template?.id ?? ""}
                  disabled={next !== undefined || choices.length === 0}
                  onChange={(e) => {
                    setTemplateId(e.target.value);
                  }}
                >
                  {choices.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.title}
                    </option>
                  ))}
                </select>
              </label>
              {needs.includes("brief_path") &&
                (briefs !== null ? (
                  <label className={launchStyles["field"]}>
                    Brief
                    <select
                      className={launchStyles["input"]}
                      value={chosenBrief}
                      onChange={(e) => {
                        setBrief(e.target.value);
                      }}
                    >
                      {briefs.map((b) => (
                        <option key={b} value={b}>
                          {b}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : (
                  <label className={launchStyles["field"]} htmlFor={`${id}-brief`}>
                    Brief (docs/briefs/….md; the list shows with privacy off)
                    <input
                      id={`${id}-brief`}
                      className={launchStyles["input"]}
                      value={brief}
                      aria-invalid={brief !== "" && !briefOk}
                      autoComplete="off"
                      spellCheck={false}
                      placeholder="docs/briefs/step.md"
                      onChange={(e) => {
                        setBrief(e.target.value);
                      }}
                    />
                  </label>
                ))}
              {needs.includes("slot") && (
                <label className={launchStyles["field"]}>
                  Dev-server slot (1–9)
                  <input
                    className={launchStyles["input"]}
                    inputMode="numeric"
                    value={slot}
                    aria-invalid={!slotOk}
                    onChange={(e) => {
                      setSlot(e.target.value);
                    }}
                  />
                </label>
              )}
              {!script && (
                <label className={launchStyles["field"]}>
                  Model
                  <select
                    className={launchStyles["input"]}
                    value={chosenModel}
                    disabled={template === undefined}
                    onChange={(e) => {
                      setModel(e.target.value);
                    }}
                  >
                    {(template?.models ?? []).map((m) => (
                      <option key={m} value={m}>
                        {m}
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>
            {options.isPending && repo !== "" && (
              <p className={shellStyles["row-note"]}>Reading the templates…</p>
            )}
            {options.isError && (
              <p role="alert" className={shellStyles["agents-problem"]}>
                {launchProblem(options.error, "The templates could not be read.")}
              </p>
            )}
            {options.data !== undefined && choices.length === 0 && (
              <p className={shellStyles["row-note"]}>
                {next === undefined
                  ? "No template at the template ref can start a launch."
                  : "That step's template is not at the template ref yet."}
              </p>
            )}
            {template?.may_run_commands === true && (
              <p className={launchStyles["warn"]}>
                {script
                  ? "This runs code from the worktree: the code under test can run anything you can. The next screen lists every command."
                  : "This template may run commands."}
              </p>
            )}
            {problem !== null && (
              <p role="alert" className={shellStyles["agents-problem"]}>
                {problem}
              </p>
            )}
            <div className={dialogStyles["dialogButtons"]}>
              <Button onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button type="submit" variant="primary" disabled={busy || !ready}>
                {busy ? "Preparing…" : "Review the launch"}
              </Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
