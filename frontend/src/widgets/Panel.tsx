import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { Component, useEffect, useRef, useState, type ErrorInfo, type ReactNode } from "react";
import {
  useRefresh,
  useSource,
  type RefreshKey,
  type Source,
  type SourceBodies,
  type SourceKey,
} from "@/api/useSource";
import { WARMUP_LATE_TEXT, WARMUP_LOADING_TEXT } from "@/api/agents";
import { timeAgo } from "@/lib/format";
import { EditHandles, useEditChrome } from "@/layout/edit/chrome";
import { Button, Card, IconButton, StatusPill, Tooltip } from "@/ui";
import { NowContext, useNow } from "./clock";
import styles from "./Panel.module.css";
import { PrivacyProvider, type PrivacyLevel } from "./privacy";
import { WidgetSettingsButton } from "./settings/WidgetSettingsDialog";
import type { ReadySource, WidgetDefinition, WidgetSize } from "./types";

const REFRESH_KEYS: readonly SourceKey[] = ["weather", "finance", "hn", "news", "git"] satisfies RefreshKey[];

function refreshKeyOf(definition: WidgetDefinition): RefreshKey | null {
  const key = definition.sources[0];
  return REFRESH_KEYS.includes(key) ? (key as RefreshKey) : null;
}

interface BoundaryProps {
  children: ReactNode;
  onRetry: () => void;
  widgetId: string;
}

/** A throw in the widget shows "This widget crashed" and a Retry; the rest of the app keeps working. */
class WidgetBoundary extends Component<BoundaryProps, { crashed: boolean }> {
  override state = { crashed: false };

  static getDerivedStateFromError(): { crashed: boolean } {
    return { crashed: true };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // The log names the widget and the component stack for the developer; the screen shows nothing of the error.
    console.error(`Widget "${this.props.widgetId}" crashed: ${error.message}`, info.componentStack);
  }

  override render(): ReactNode {
    if (!this.state.crashed) return this.props.children;
    return (
      <div role="alert" className={styles["crash"]}>
        <p className={styles["crash-title"]}>This widget crashed</p>
        <Button
          onClick={() => {
            this.setState({ crashed: false });
            this.props.onRetry();
          }}
        >
          Retry
        </Button>
      </div>
    );
  }
}

/** Makes the card's body inert while `inert` is true (edit mode): nothing in it can be clicked, focused or read out as a control. */
function useInertBody(inert: boolean) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    const body = ref.current?.querySelector<HTMLElement>("[data-card-body]");
    if (body === null || body === undefined) return;
    body.inert = inert;
    return () => {
      body.inert = false;
    };
  }, [inert]);
  return ref;
}

function RefreshButton({ keyName, title }: { keyName: RefreshKey; title: string }) {
  const refresh = useRefresh(keyName);
  return (
    <IconButton
      aria-label={`Refresh ${title}`}
      className={styles["small-icon"]}
      disabled={refresh.isPending}
      onClick={() => {
        refresh.mutate();
      }}
    >
      <svg
        viewBox="0 0 24 24"
        width="16"
        height="16"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M20 12a8 8 0 1 1-2.5-5.8" />
        <path d="M20 4v5h-5" />
      </svg>
    </IconButton>
  );
}

/** The age of the data ("58 s ago"). A leaf of its own, so the 1 s tick re-renders this text and not the widget body. */
function Age({ fetchedAt }: { fetchedAt: string }) {
  return <>{timeAgo(fetchedAt, useNow())}</>;
}

/** Text shown when a source error is hidden: a widget that masks anything must not print the backend's raw error. */
export const GENERIC_STALE_ERROR = "Source error";
export const GENERIC_UNAVAILABLE_REASON = "Data unavailable";

/**
 * The error as it may be shown: the widget's own mapping when it knows the text; otherwise the raw error at privacy
 * `off` (or for a widget with no privacy rule) and `generic` from `semi` up. Real finance errors name symbols
 * ("VOO: last_price invalid"), so a raw one is a leak (W2 review).
 */
export function visibleError(
  definition: WidgetDefinition,
  error: string,
  privacy: PrivacyLevel,
  generic: string,
): string {
  const mapped = definition.reason?.(error) ?? null;
  if (mapped !== null) return mapped;
  return definition.privacy !== "none" && privacy !== "off" ? generic : error;
}

function StalePill({
  source,
  definition,
  privacy,
}: {
  source: Source<unknown>;
  definition: WidgetDefinition;
  privacy: PrivacyLevel;
}) {
  const now = useNow();
  const age = source.fetchedAt === null ? null : timeAgo(source.fetchedAt, now);
  const error =
    source.error === null ? null : visibleError(definition, source.error, privacy, GENERIC_STALE_ERROR);
  const detail = [age === null ? null : `updated ${age}`, error].filter((part) => part !== null).join(" · ");
  return (
    <Tooltip content={detail === "" ? "The data is out of date" : detail}>
      <button
        type="button"
        className={styles["stale"]}
        aria-label={detail === "" ? "Stale" : `Stale: ${detail}`}
      >
        <StatusPill tone="warn">Stale</StatusPill>
      </button>
    </Tooltip>
  );
}

export interface PanelViewProps {
  definition: WidgetDefinition;
  source: Source<unknown>;
  privacy: PrivacyLevel;
  size: WidgetSize;
  /** Pins the clock for the age (tests); the live Panel leaves it out and the shared tick is used. */
  now?: number;
  /** Extra header controls (the connected Panel passes the refresh button). */
  actions?: ReactNode;
  /** What stays in the header while the layout is edited (the settings gear). */
  editActions?: ReactNode;
}

/**
 * The frame every widget lives in, for a given source state (plan §5): title and meta, loading skeleton, unavailable
 * text, the stale pill, the crash boundary and the header actions. It reads no data itself, so a test can hand it any
 * state; `Panel` is this plus the real data.
 */
export function PanelView({
  definition,
  source: wholeSource,
  privacy,
  size,
  now,
  actions,
  editActions,
}: PanelViewProps) {
  // The source as this card sees it (Weather: its own place's freshness, not the first failing place's).
  const source: Source<unknown> =
    definition.cardSource?.(wholeSource as Source<SourceBodies[SourceKey]>) ?? wholeSource;
  const [attempt, setAttempt] = useState(0);
  const edit = useEditChrome();
  const cardRef = useInertBody(edit !== null);
  const ready = source.status === "ok" && source.data !== null;
  const metaText: ReactNode = !ready ? null : definition.meta === undefined ? (
    source.fetchedAt === null ? null : (
      <Age fetchedAt={source.fetchedAt} />
    )
  ) : (
    definition.meta(source.data as SourceBodies[SourceKey])
  );

  // While the layout is edited the header carries the move handle and the remove button instead of the data's age and
  // actions, and the body (links, buttons, tooltips) is inert; the data underneath keeps updating.
  const meta =
    edit !== null ? (
      <EditHandles chrome={edit}>{editActions}</EditHandles>
    ) : (
      <PrivacyProvider level={privacy}>
        <span className={styles["meta"]}>
          {ready && source.stale && <StalePill source={source} definition={definition} privacy={privacy} />}
          {metaText !== null && <span className={styles["meta-text"] ?? ""}>{metaText}</span>}
          {actions}
        </span>
      </PrivacyProvider>
    );

  const Body = definition.Component;
  const card = (
    <Card
      ref={cardRef}
      header={{ title: definition.title, meta }}
      aria-busy={source.status === "loading" ? true : undefined}
      className={styles["panel"] ?? ""}
      scrollBody
    >
      {source.status === "loading" && (
        <div className={styles["skeleton"]}>
          {/* wi-m: an agents answer the server has not finished reading says so, quietly, above the skeleton */}
          {source.warmup === "loading" ? (
            <p className={styles["reason"]}>{WARMUP_LOADING_TEXT}</p>
          ) : (
            <VisuallyHidden>Loading</VisuallyHidden>
          )}
          <span aria-hidden="true" className={styles["line"]} />
          <span aria-hidden="true" className={styles["line-short"]} />
          <span aria-hidden="true" className={styles["block"]} />
        </div>
      )}
      {source.status === "unavailable" && (
        <div>
          <p className={styles["note"]}>Not available yet</p>
          {source.error !== null && (
            <p className={styles["reason"]}>
              {visibleError(definition, source.error, privacy, GENERIC_UNAVAILABLE_REASON)}
            </p>
          )}
        </div>
      )}
      {ready && source.warmup === "late" && (
        <p className={styles["reason"]}>{WARMUP_LATE_TEXT}</p> // wi-m: rows from a view still catching up
      )}
      {ready && (
        <PrivacyProvider level={privacy}>
          <WidgetBoundary
            widgetId={definition.id}
            onRetry={() => {
              setAttempt((n) => n + 1);
            }}
          >
            <Body key={attempt} source={source as ReadySource<SourceKey>} privacy={privacy} size={size} />
          </WidgetBoundary>
        </PrivacyProvider>
      )}
    </Card>
  );
  return now === undefined ? card : <NowContext value={now}>{card}</NowContext>;
}

export interface PanelProps {
  definition: WidgetDefinition;
  privacy: PrivacyLevel;
  size: WidgetSize;
}

/**
 * A widget in its frame, on live data: reads the widget's first source key, offers a refresh where V1 had one and, for a
 * widget that declares `settings`, the gear that opens its settings dialog.
 */
export function Panel({ definition, privacy, size }: PanelProps) {
  const source = useSource(definition.sources[0]);
  const refreshKey = refreshKeyOf(definition);
  const settings = definition.settings;
  const gear =
    settings === undefined ? undefined : (
      <WidgetSettingsButton
        definition={definition}
        spec={settings}
        privacy={privacy}
        {...(styles["small-icon"] === undefined ? {} : { className: styles["small-icon"] })}
      />
    );
  return (
    <PanelView
      editActions={gear}
      definition={definition}
      source={source}
      privacy={privacy}
      size={size}
      actions={
        refreshKey === null && settings === undefined ? undefined : (
          <>
            {gear}
            {refreshKey !== null && <RefreshButton keyName={refreshKey} title={definition.title} />}
          </>
        )
      }
    />
  );
}

/** A layout names a widget that no folder provides (an old saved layout, a typo): a placeholder, never a crash. */
export function UnknownWidgetPanel({ id }: { id: string }) {
  const edit = useEditChrome();
  const cardRef = useInertBody(edit !== null);
  return (
    <Card
      ref={cardRef}
      header={{ title: id, ...(edit === null ? {} : { meta: <EditHandles chrome={edit} /> }) }}
      className={styles["panel"] ?? ""}
      scrollBody
    >
      <p className={styles["note"]}>Widget not available</p>
    </Card>
  );
}
