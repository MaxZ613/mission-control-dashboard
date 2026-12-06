import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { useId, useState } from "react";
import {
  startsCollapsed,
  summaryHeadline,
  summarySections,
  type SummaryHeadline,
  type SummarySection,
} from "./summarySections";
import styles from "@/shell/launch.module.css";

/*
 * B8a: a summary (a launch's, or a settings change's) as labelled sections of key/value rows, tool rules as lists, the
 * launcher's own deny rules in a "Safety rules (N)" disclosure, and callouts for what deserves a second look. The text
 * shown is the summary's own lines; Hello signs the summary string as the collector sent it, never this rendering.
 */

function Rules({ label, rules }: { label: string; rules: string[] }) {
  if (rules.length === 0) return null;
  return (
    <div className={styles["kv"]}>
      <span className={styles["kvKey"]}>{label}</span>
      <ul className={styles["rules"]} aria-label={label}>
        {rules.map((rule, i) => (
          <li key={`${String(i)}:${rule}`} className="mono">
            {rule}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Section({ section }: { section: SummarySection }) {
  const heading = `summary-${section.id}`;
  return (
    <section className={styles["summarySection"]} aria-labelledby={heading} data-summary-section={section.id}>
      <h3 id={heading}>{section.title}</h3>
      {section.rows.map((row, i) =>
        row.key === null ? (
          <p key={`${String(i)}:${row.line}`} className={styles["plain"]} data-summary-line="">
            {row.value}
          </p>
        ) : (
          <div key={`${String(i)}:${row.line}`} className={styles["kv"]} data-summary-line="">
            <span className={styles["kvKey"]}>{row.key}</span>
            <span className={`${styles["kvValue"] ?? ""} ${row.mono ? "mono" : ""}`}>{row.value}</span>
          </div>
        ),
      )}
      <Rules label="Allowed" rules={section.allowed} />
      <Rules label="Denied" rules={section.denied} />
      {section.safety.length > 0 && (
        <details className={styles["disclosure"]}>
          <summary>Safety rules ({section.safety.length})</summary>
          <ul className={styles["rules"]} aria-label="Safety rules">
            {section.safety.map((rule, i) => (
              <li key={`${String(i)}:${rule}`} className="mono">
                {rule}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

/*
 * wi-i: the headline (what runs, where, the model or profile, a chip per callout) leads; the agent-request callout
 * leads it, in full. Every callout is in the headline, so nothing worth a second look sits behind the disclosure.
 */
function Headline({ headline }: { headline: SummaryHeadline }) {
  const lead = headline.chips.find((c) => c.id === "agent-request");
  const chips = headline.chips.filter((c) => c.id !== "agent-request");
  return (
    <div className={styles["headline"]} data-summary-headline="">
      {lead !== undefined && (
        <p className={`${styles["callout"] ?? ""} ${styles["leadCallout"] ?? ""}`} data-callout={lead.id}>
          {lead.text}
        </p>
      )}
      {headline.fields.length > 0 && (
        <dl className={styles["headlineFields"]}>
          {headline.fields.map((f) => (
            <div key={f.id} className={styles["headlineField"]} data-headline-field={f.id}>
              <dt>{f.label}</dt>
              <dd>{f.text}</dd>
            </div>
          ))}
        </dl>
      )}
      {chips.length > 0 && (
        <ul className={styles["chips"]} aria-label="Worth a second look">
          {chips.map((c) => (
            <li key={c.id} className={styles["chip"]} data-callout={c.id}>
              <span aria-hidden="true">{c.short}</span>
              <VisuallyHidden>{c.text}</VisuallyHidden>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function SummaryView({
  summary,
  mayRunCommands = false,
  label,
}: {
  summary: string;
  mayRunCommands?: boolean;
  label: string;
}) {
  const headline = summaryHeadline(summary, mayRunCommands);
  const sections = summarySections(summary);
  // an agent's claim never sits behind a click: with a headline, the request's section stays open above the toggle
  const request = headline === null ? undefined : sections.find((s) => s.id === "request");
  const rest = request === undefined ? sections : sections.filter((s) => s !== request);
  const lines = rest.reduce(
    (n, s) => n + s.rows.length + s.allowed.length + s.denied.length + s.safety.length,
    0,
  );
  // planner decision: with a headline the full sections start collapsed; without one they show open, as before. Second
  // review: only a task launch, saved job or restart, never an agent's request (startsCollapsed). Every render (R5).
  // A loop launch stays open (second review R-I-1: its limits and cost are what Hello approves; 5.2 SF1 took back the
  // C9 U-16 fold that hid them behind "Full summary").
  const collapsible = startsCollapsed(summary, headline);
  const [expanded, setExpanded] = useState(false);
  const open = !collapsible || expanded;
  const regionId = useId();
  return (
    <>
      {headline !== null && <Headline headline={headline} />}
      {request !== undefined && (
        <div className={styles["requestBox"]} data-summary-request="">
          <Section section={request} />
        </div>
      )}
      {collapsible && (
        <button
          type="button"
          className={styles["fullToggle"]}
          aria-expanded={open}
          aria-controls={regionId}
          onClick={() => {
            setExpanded((was) => !was);
          }}
        >
          <span aria-hidden="true" className={styles["caret"]}>
            {open ? "▾" : "▸"}
          </span>
          Full summary ({lines} {lines === 1 ? "line" : "lines"})
        </button>
      )}
      {/* focusable, so the keyboard can scroll a long summary (axe scrollable-region-focusable) */}
      {(headline === null || rest.length > 0) && (
        <div
          id={regionId}
          className={styles["summary"]}
          data-launch-summary=""
          // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrollable region
          tabIndex={0}
          role="region"
          aria-label={label}
          hidden={!open}
        >
          {rest.map((section) => (
            <Section key={section.id} section={section} />
          ))}
        </div>
      )}
    </>
  );
}
