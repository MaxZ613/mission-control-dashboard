import { AxisBottom, AxisLeft } from "@visx/axis";
import { Group } from "@visx/group";
import { scaleLinear } from "@visx/scale";
import { LinePath } from "@visx/shape";
import { useState } from "react";
import { ArcGauge, MiniBars, ProgressBar, Ring, Sparkline } from "@/charts";
import { bytesRate, compact, countdown, money, percent, signedPercent, timeAgo } from "@/lib/format";
import { DISK_BAR_SCALE, NETWORK_BAR_SCALE, barFraction, systemTone } from "@/lib/tone";
import { ThemeProvider, useResolvedTheme, type ThemeSetting } from "@/theme/theme";
import { ACCENTS, DENSITIES, accentColors, type AccentName, type DensityName } from "@/theme/tokens";
import {
  Button,
  Card,
  Chip,
  IconButton,
  NavItem,
  Row,
  Segmented,
  StatusPill,
  SwatchGroup,
  Toggle,
  Tooltip,
} from "@/ui";
import styles from "./gallery.module.css";

const THEME_OPTIONS = [
  { value: "dark", label: "Dark" },
  { value: "light", label: "Light" },
  { value: "system", label: "System" },
] as const;

const DENSITY_OPTIONS = DENSITIES.map((value) => ({
  value,
  label: value === "compact" ? "Compact" : "Comfortable",
}));

const BARS = [8, 12, 9, 14, 20, 16, 11, 18, 25, 22, 15, 19, 28, 24, 17, 21, 30, 26, 23, 27];
const VOO = [412, 415, 413, 418, 421, 419, 424, 428, 426, 431];
const SCHD = [27.4, 27.3, 27.1, 27.2, 26.9, 26.8, 26.9, 26.7, 26.6, 26.5];
const HISTORY = [120, 180, 150, 260, 340, 300, 410, 380, 450, 420, 390, 440];
const NOW = Date.UTC(2026, 10, 13, 12, 0, 0);

/** The one visx import: proves the axis packages bundle and tree-shake (W2 builds the real rate history). */
function AxisDemo() {
  const width = 360;
  const height = 150;
  const margin = { top: 8, right: 8, bottom: 24, left: 36 };
  const x = scaleLinear<number>({
    domain: [0, HISTORY.length - 1],
    range: [0, width - margin.left - margin.right],
  });
  const y = scaleLinear<number>({ domain: [0, 500], range: [height - margin.top - margin.bottom, 0] });
  const axis = { stroke: "var(--card-border)", tickStroke: "var(--card-border)" };
  const tickLabel = () => ({ fill: "var(--muted)", fontSize: 11, textAnchor: "middle" as const });
  return (
    <svg
      viewBox={`0 0 ${String(width)} ${String(height)}`}
      role="img"
      aria-label="Rate history, tokens per minute in thousands"
      style={{ width: "100%", height: "auto" }}
    >
      <Group left={margin.left} top={margin.top}>
        <AxisLeft
          scale={y}
          numTicks={4}
          {...axis}
          tickLabelProps={() => ({ ...tickLabel(), textAnchor: "end", dx: -4, dy: 3 })}
        />
        <AxisBottom
          scale={x}
          top={height - margin.top - margin.bottom}
          numTicks={4}
          {...axis}
          tickLabelProps={tickLabel}
        />
        <LinePath<number>
          data={HISTORY}
          x={(_, i) => x(i)}
          y={(d) => y(d)}
          fill="none"
          strokeWidth={2}
          style={{ stroke: "var(--accent)" }}
        />
      </Group>
    </svg>
  );
}

const TOKEN_SWATCHES = [
  "bg",
  "card",
  "text",
  "muted",
  "track",
  "accent",
  "accent2",
  "green",
  "amber",
  "red",
] as const;

interface ControlsProps {
  theme: ThemeSetting;
  setTheme: (value: ThemeSetting) => void;
  accent: AccentName;
  setAccent: (value: AccentName) => void;
  density: DensityName;
  setDensity: (value: DensityName) => void;
  still: boolean;
  setStill: (value: boolean) => void;
}

function Controls(props: ControlsProps) {
  const resolved = useResolvedTheme();
  return (
    <Card className={styles["span-12"]} header={{ title: "Gallery controls", meta: `${resolved} theme` }}>
      <div className={styles["controls"]}>
        <Segmented label="Theme" options={THEME_OPTIONS} value={props.theme} onValueChange={props.setTheme} />
        <SwatchGroup
          label="Accent"
          value={props.accent}
          onValueChange={props.setAccent}
          options={ACCENTS.map((value) => ({
            value,
            label: value.charAt(0).toUpperCase() + value.slice(1),
            color: accentColors[resolved][value].accent,
          }))}
        />
        <Segmented
          label="Density"
          options={DENSITY_OPTIONS}
          value={props.density}
          onValueChange={props.setDensity}
        />
        <Toggle label="Reduce motion" checked={props.still} onCheckedChange={props.setStill} />
      </div>
    </Card>
  );
}

function Panels({ still }: { still: boolean }) {
  const animate = !still;
  const [on, setOn] = useState(true);
  const [segment, setSegment] = useState<"a" | "b" | "c">("a");
  const [page, setPage] = useState("Overview");
  const rate = 412_000;
  const scale = 1_000_000;
  const net = 9.5 * 1024 * 1024;
  const disk = 61 * 1024 * 1024;
  return (
    <>
      <Card className={styles["span-5"]} header={{ title: "System", meta: "1 s" }}>
        <div className={styles["rings"]}>
          <Ring value={23} aria-label="CPU 23 percent" animate={animate} />
          <Ring value={71} aria-label="Memory 71 percent" animate={animate} />
          <Ring value={88} aria-label="Disk 88 percent" animate={animate} />
        </div>
        <div className={styles["labels"]}>
          <span>CPU</span>
          <span>Memory</span>
          <span>Disk</span>
        </div>
        <Row>
          <span>Network</span>
          <span className="mono">{bytesRate(net)}</span>
          <ProgressBar
            value={barFraction(net, NETWORK_BAR_SCALE) * 100}
            aria-label="Network"
            animate={animate}
          />
        </Row>
        <Row>
          <span>Disk I/O</span>
          <span className="mono">{bytesRate(disk)}</span>
          <ProgressBar
            value={barFraction(disk, DISK_BAR_SCALE) * 100}
            aria-label="Disk I/O"
            tone={systemTone(barFraction(disk, DISK_BAR_SCALE) * 100)}
            animate={animate}
          />
        </Row>
      </Card>

      <Card className={styles["span-4"]} header={{ title: "Gauge", meta: timeAgo(NOW - 58_000, NOW) }}>
        <div className={styles["gauge"]}>
          <ArcGauge
            value={rate}
            max={scale}
            label={compact(rate)}
            sub="per min"
            aria-label="Rate: 412K of 1M"
            animate={animate}
          />
        </div>
        <MiniBars values={BARS} aria-label="Last 20 values" />
        <ProgressBar value={34} aria-label="Quota" tone="gradient" animate={animate} />
      </Card>

      <Card className={styles["span-3"]} header={{ title: "Markets", meta: "delayed" }}>
        <div className={styles["ticker"]}>
          <div>
            <strong className="mono">VOO {money(431.2)}</strong>
            <span className={styles["up"]}>{signedPercent(0.8)}</span>
          </div>
          <Sparkline points={VOO} area aria-label="VOO, rising" />
        </div>
        <div className={styles["ticker"]}>
          <div>
            <strong className="mono">SCHD {money(26.5)}</strong>
            <span className={styles["down"]}>{signedPercent(-0.3)}</span>
          </div>
          <Sparkline points={SCHD} area color="red" aria-label="SCHD, falling" />
        </div>
      </Card>

      <Card className={styles["span-6"]} header={{ title: "Controls", meta: "all states" }}>
        <div className={styles["stack"]}>
          <div className={styles["line"]}>
            <Button>Default</Button>
            <Button variant="primary">Primary</Button>
            <Button disabled>Disabled</Button>
            <IconButton aria-label="Refresh">↻</IconButton>
            <Tooltip content="Last fetch failed">
              <Button>Hover or focus me</Button>
            </Tooltip>
          </div>
          <div className={styles["line"]}>
            <NavItem
              active={page === "Overview"}
              onClick={() => {
                setPage("Overview");
              }}
            >
              Overview
            </NavItem>
            <NavItem
              active={page === "Focus"}
              onClick={() => {
                setPage("Focus");
              }}
            >
              Focus
            </NavItem>
          </div>
          <div className={styles["line"]}>
            <Toggle label="Enabled" checked={on} onCheckedChange={setOn} />
            <Toggle label="Off" checked={false} onCheckedChange={() => undefined} />
            <Toggle label="Disabled" checked disabled onCheckedChange={() => undefined} />
          </div>
          <Segmented
            label="Segments"
            options={[
              { value: "a", label: "One" },
              { value: "b", label: "Two" },
              { value: "c", label: "Three" },
            ]}
            value={segment}
            onValueChange={setSegment}
          />
          <div className={styles["line"]}>
            <Chip>Accent chip</Chip>
            <StatusPill tone="ok">CONNECTED</StatusPill>
            <StatusPill tone="warn">Stale</StatusPill>
            <StatusPill tone="bad">Disconnected</StatusPill>
            <StatusPill tone="muted">Idle</StatusPill>
          </div>
        </div>
      </Card>

      <Card className={styles["span-6"]} header={{ title: "Rate history (visx)", meta: "axis chart" }}>
        <AxisDemo />
      </Card>

      <Card className={styles["span-6"]} header={{ title: "Formatters", meta: "mono" }}>
        <Row>
          <span>bytesRate(1536)</span>
          <span className="mono">{bytesRate(1536)}</span>
        </Row>
        <Row>
          <span>compact(41 200 000)</span>
          <span className="mono">{compact(41_200_000)}</span>
        </Row>
        <Row>
          <span>percent(71.4, 1)</span>
          <span className="mono">{percent(71.4, 1)}</span>
        </Row>
        <Row>
          <span>countdown(138 000)</span>
          <span className="mono">{countdown(138_000)}</span>
        </Row>
        <Row>
          <span>money(NaN)</span>
          <span className="mono">{money(Number.NaN)}</span>
        </Row>
      </Card>

      <Card className={styles["span-6"]} header={{ title: "Colour tokens", meta: "current theme" }}>
        <div className={styles["tokens"]}>
          {TOKEN_SWATCHES.map((name) => (
            <div key={name} className={styles["token"]}>
              <span className={styles["chipbox"]} style={{ background: `var(--${name})` }} />
              <span className="mono">--{name}</span>
            </div>
          ))}
        </div>
      </Card>
    </>
  );
}

/** The dev-only component gallery (served at /gallery.html, not part of the production build). */
export function Gallery() {
  const [theme, setTheme] = useState<ThemeSetting>("dark");
  const [accent, setAccent] = useState<AccentName>("cyan");
  const [density, setDensity] = useState<DensityName>("comfortable");
  const [still, setStill] = useState(false);
  return (
    <ThemeProvider theme={theme} accent={accent} density={density}>
      <main className={styles["page"]} data-still={still ? "true" : "false"}>
        <h1 className={styles["title"]}>Component gallery</h1>
        <div className={styles["grid"]}>
          <Controls
            theme={theme}
            setTheme={setTheme}
            accent={accent}
            setAccent={setAccent}
            density={density}
            setDensity={setDensity}
            still={still}
            setStill={setStill}
          />
          <Panels still={still} />
        </div>
      </main>
    </ThemeProvider>
  );
}
