import type { AgentsUsage, Cost, UsageTotal } from "@/api/agents";
import { compact, money } from "@/lib/format";
import { Private } from "../privacy";
import type { WidgetProps } from "../types";
import styles from "../agents-status/Agents.module.css";
import { AgentIcon, kindName } from "../agents-status/common";

const DASH = "—";

/** The cost of one total as text: "$x" when every request is priced, "≥ $x" when only some are, "—" when none is. */
export function costText(cost: Cost): string {
  if (cost.usd === null) return DASH;
  return cost.complete ? money(cost.usd) : `≥ ${money(cost.usd)}`;
}

/**
 * The hint under a cost: why it is "—" or "≥", or the label of its weakest basis ("estimate (subscription)", "estimate
 * (tier-mapped)", "estimate (assumed model)"), then the server's note ("incl. 2 images") when it has one.
 */
export function costHint(cost: Cost): string {
  if (cost.masked) return withNote("hidden", cost);
  if (cost.usd === null)
    return withNote(cost.requests === 0 ? "no requests" : "no price for these models", cost);
  const label = cost.label ?? "estimate";
  return withNote(
    cost.complete
      ? label
      : `${label} · ${String(cost.priced_requests)} of ${String(cost.requests)} requests priced`,
    cost,
  );
}

function withNote(hint: string, cost: Cost): string {
  return cost.note ? `${hint} · ${cost.note}` : hint;
}

function CostLine({ name, cost }: { name: string; cost: Cost }) {
  const text = costText(cost);
  return (
    <div className={styles["cost"]}>
      <span>
        {name}:{" "}
        <span className="mono">
          {text === DASH || cost.masked ? text : <Private level="amounts">{text}</Private>}
        </span>
      </span>
      <span>{costHint(cost)}</span>
    </div>
  );
}

const ZERO: UsageTotal = {
  input: 0,
  output: 0,
  cache_read: 0,
  cache_write: 0,
  total: 0,
  requests: 0,
  cost: {
    usd: null,
    complete: false,
    basis: "unknown",
    label: null,
    note: null,
    priced_requests: 0,
    requests: 0,
    masked: false,
  },
};

/** Every kind seen in the week (the widest window), the order the server sent; a kind with only reported usage too. */
export function usageKinds(data: AgentsUsage): string[] {
  const kinds = new Set<string>();
  for (const name of ["week", "today", "five_hours"] as const) {
    for (const kind of Object.keys(data.windows[name].kinds)) kinds.add(kind);
    for (const kind of Object.keys(data.windows[name].reported ?? {})) kinds.add(kind);
  }
  return [...kinds];
}

/** A model row's amount: its tokens, or (A8) its billed images when it has images and no tokens (an image model). */
export function modelAmount(total: UsageTotal): string {
  const images = total.images ?? 0;
  if (total.total === 0 && images > 0) return `${compact(images)} image${images === 1 ? "" : "s"}`;
  return `${compact(total.total)} tok`;
}

/** A3d: what the source itself reported (the enterprise install's usage ledger), beside the estimate, never added to it. */
function ReportedLines({ today, week }: { today: UsageTotal; week: UsageTotal }) {
  return (
    <>
      <div className={styles["cost"]}>
        <span>
          Reported by the app:{" "}
          <span className="mono">
            {compact(today.total)} today · {compact(week.total)} 7 days
          </span>
        </span>
        <span>usage ledger</span>
      </div>
      {week.cost.usd !== null && <CostLine name="Reported 7 days" cost={week.cost} />}
    </>
  );
}

/** Tokens today / this week / the current 5-hour window per agent kind, the costs, and today's models. */
export function AgentsUsageBody({ source }: WidgetProps<"agents-usage">) {
  const data = source.data;
  const kinds = usageKinds(data);
  if (kinds.length === 0)
    return (
      <div className={styles["body"]}>
        <div className={styles["empty"]}>
          <span>No agent usage this week</span>
        </div>
      </div>
    );
  return (
    <div className={styles["body"]}>
      {kinds.map((kind) => {
        const today = data.windows.today.kinds[kind] ?? ZERO;
        const week = data.windows.week.kinds[kind] ?? ZERO;
        const five = data.windows.five_hours.kinds[kind] ?? ZERO;
        const reportedWeek = data.windows.week.reported?.[kind];
        const models = Object.entries(data.windows.today.models[kind] ?? {}).sort(
          (a, b) => b[1].total - a[1].total,
        );
        return (
          <section key={kind} className={styles["kind"]} aria-label={`${kindName(kind)} usage`}>
            <div className={styles["kindHead"]}>
              <AgentIcon kind={kind} />
              <span>{kindName(kind)}</span>
            </div>
            <dl className={styles["stats"]}>
              <div>
                <dt>Today</dt>
                <dd className="mono">{compact(today.total)}</dd>
              </div>
              <div>
                <dt>5-hour window</dt>
                <dd className="mono">{compact(five.total)}</dd>
              </div>
              <div>
                <dt>7 days</dt>
                <dd className="mono">{compact(week.total)}</dd>
              </div>
            </dl>
            <CostLine name="Today" cost={today.cost} />
            <CostLine name="7 days" cost={week.cost} />
            {reportedWeek !== undefined && (
              <ReportedLines today={data.windows.today.reported?.[kind] ?? ZERO} week={reportedWeek} />
            )}
            {models.length > 0 && (
              <ul className={styles["list"]} aria-label={`${kindName(kind)} models today`}>
                {models.map(([model, total]) => (
                  <li key={model} className={styles["cost"]}>
                    <span>{model === "other" ? "Other models" : model}</span>
                    <span className="mono">{modelAmount(total)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        );
      })}
    </div>
  );
}
