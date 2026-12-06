import { useId } from "react";
import type { NextStep, Pipeline, PipelineStep, StepState } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { duration } from "@/widgets/agents-status/common";
import { stepLabel } from "@/widgets/agents-status/treeModel";
import type { PrivacyLevel } from "@/widgets/privacy";
import { useLaunches } from "./launch";
import { NEXT_TITLES } from "./PipelineDialog";
import strip from "./FlowStrip.module.css";

/*
 * B6b: the pipeline flow strip (docs/briefs/s4-b6b-tree.md). In a pipeline step's Run details, the pipeline's steps
 * left to right (implementer → second review → fix round → second review, round 1 → …), each with its state, the
 * verdict (the agent's own claim) and how long it took; the open run marked; a step with a known run opens it. The
 * next step the launcher offers shows as a dashed ghost at the end (display only: starting it stays in the Launched
 * section). Only plain elements: no graph library.
 */

const STATE_TEXT: Record<StepState, string> = {
  running: "Running",
  finished: "Finished",
  stopped: "Stopped",
  error: "Error",
};

/** The pipeline a run belongs to, from the live answer's tree: by its step's run, else by the launch's pipeline id. */
export function findPipeline(
  pipelines: readonly Pipeline[],
  runId: string,
  pipelineId: string | null | undefined,
): Pipeline | undefined {
  return (
    pipelines.find((p) => p.steps.some((s) => s.run_id === runId)) ??
    (pipelineId == null ? undefined : pipelines.find((p) => p.pipeline_id === pipelineId))
  );
}

/** The next step the launcher offers after the pipeline's last step (null when none, or the launch list lacks it). */
export function ghostNext(
  pipeline: Pipeline,
  launches: readonly { launch_id: string; next: NextStep }[] | undefined,
): NonNullable<NextStep> | null {
  const last = pipeline.steps[pipeline.steps.length - 1];
  if (last === undefined || launches === undefined) return null;
  return launches.find((l) => l.launch_id === last.launch_id)?.next ?? null;
}

function StepBody({ step }: { step: PipelineStep }) {
  return (
    <>
      <span className={strip["name"]}>{stepLabel(step.step, step.fix_round) ?? "step"}</span>
      <span className={strip["facts"]}>
        <span data-step-state={step.state}>{STATE_TEXT[step.state]}</span>
        {step.seconds !== null && <span className="mono">{duration(step.seconds)}</span>}
      </span>
      {step.verdict !== null && (
        <span className={strip["verdict"]} title="The reviewer agent's verdict (its own claim)">
          verdict: {step.verdict} <span className={strip["claim"]}>(the agent's claim)</span>
        </span>
      )}
      {step.checks_passed !== null && (
        <span
          className={strip["verdict"]}
          data-checks={step.checks_passed ? "pass" : "fail"}
          title="Every check exited 0 (the run's own output)"
        >
          checks: {step.checks_passed ? "pass" : "fail"}
        </span>
      )}
    </>
  );
}

export function FlowStripView({
  pipeline,
  runId,
  next,
  onOpen,
  partial = false,
}: {
  pipeline: Pipeline;
  runId: string;
  next: NonNullable<NextStep> | null;
  onOpen: (runId: string, el: HTMLElement) => void;
  /** The live answer is still catching up (`partial`): the board's own "still loading" hint (5.2 RW: one wording). */
  partial?: boolean;
}) {
  const headingId = useId();
  return (
    <section className={strip["section"]} aria-labelledby={headingId}>
      <h3 id={headingId}>Pipeline</h3>
      {/* its own side-scroll box: a long pipeline scrolls here, never the page */}
      {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scroll box keyboard users can scroll */}
      <div className={strip["scroll"]} tabIndex={0} role="region" aria-label="Pipeline steps, left to right">
        <ol className={strip["strip"]}>
          {pipeline.steps.map((step, i) => {
            const current = step.run_id === runId;
            const runOf = step.run_id;
            return (
              <li
                key={step.launch_id}
                className={strip["step"]}
                data-flow-step={step.step ?? ""}
                data-step-state={step.state}
                aria-current={current ? "step" : undefined}
              >
                {i > 0 && (
                  <span className={strip["arrow"]} aria-hidden="true">
                    →
                  </span>
                )}
                {runOf === null ? (
                  <span
                    className={strip["card"]}
                    aria-disabled="true"
                    title="The store holds no run for this step yet"
                  >
                    <StepBody step={step} />
                  </span>
                ) : current ? (
                  <span className={strip["card"]} data-current="">
                    <StepBody step={step} />
                  </span>
                ) : (
                  <button
                    type="button"
                    className={strip["card"]}
                    data-flow-open={runOf}
                    onClick={(event) => {
                      onOpen(runOf, event.currentTarget);
                    }}
                  >
                    <StepBody step={step} />
                  </button>
                )}
              </li>
            );
          })}
          {next !== null && (
            <li className={strip["step"]} data-flow-ghost={next.template_id}>
              <span className={strip["arrow"]} aria-hidden="true">
                →
              </span>
              <span className={[strip["card"], strip["ghost"]].join(" ")}>
                <span className={strip["name"]}>{NEXT_TITLES[next.template_id]}</span>
                <span className={strip["facts"]}>Next, not started</span>
              </span>
            </li>
          )}
        </ol>
      </div>
      {partial && <p className={strip["hint"]}>still loading: steps can still appear</p>}
    </section>
  );
}

/** The strip for the open run, when the live answer's tree has its pipeline (else nothing). */
export function FlowStrip({
  runId,
  pipelineId,
  privacy,
  onOpen,
}: {
  runId: string;
  pipelineId: string | null | undefined;
  privacy: PrivacyLevel;
  onOpen: (runId: string, el: HTMLElement) => void;
}) {
  const live = useSource("agents-live");
  const pipeline = findPipeline(live.data?.tree?.pipelines ?? [], runId, pipelineId);
  const launches = useLaunches(privacy, pipeline !== undefined);
  if (pipeline === undefined || pipeline.steps.length === 0) return null;
  return (
    <FlowStripView
      pipeline={pipeline}
      runId={runId}
      next={ghostNext(pipeline, launches.data?.launches)}
      onOpen={onOpen}
      partial={live.data?.partial === true}
    />
  );
}
