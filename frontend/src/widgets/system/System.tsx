import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { AnimatedNumber, FAST_GLIDE_MS, ProgressBar, Ring } from "@/charts";
import { bytesRate } from "@/lib/format";
import { barFraction, DISK_BAR_SCALE, NETWORK_BAR_SCALE } from "@/lib/tone";
import { useSettings } from "@/settings";
import { Tooltip } from "@/ui";
import type { WidgetProps } from "../types";
import styles from "./System.module.css";

interface RingItemProps {
  label: string;
  value: number;
  tip?: string;
  animate: boolean;
}

/** One ring with its label underneath; the label may carry a tooltip (the Disk label shows the drive). */
function RingItem({ label, value: raw, tip, animate }: RingItemProps) {
  // One rounded number drives the text, the label and the colour, so "70%" is never drawn in the below-70 colour.
  const value = Math.round(raw);
  return (
    <div className={styles["ring"]}>
      <Ring
        value={value}
        glideMs={FAST_GLIDE_MS}
        aria-label={`${label} ${String(value)} percent`}
        animate={animate}
      />
      {tip === undefined ? (
        <span className={styles["ring-label"]}>{label}</span>
      ) : (
        <Tooltip content={tip}>
          <button type="button" className={`${styles["ring-label"] ?? ""} ${styles["help"] ?? ""}`}>
            {label}
          </button>
        </Tooltip>
      )}
    </div>
  );
}

interface RateBarProps {
  label: string;
  total: number;
  scale: number;
  split: string;
  animate: boolean;
  /** The label with its arrows hidden from assistive tech ("Network" is read, not "down arrow up arrow"). */
  arrows?: string;
}

function RateBar({ label, total, scale, split, animate, arrows }: RateBarProps) {
  return (
    <div className={styles["rate"]}>
      <div className={styles["rate-head"]}>
        <span className={styles["rate-label"]}>
          {label}
          {arrows !== undefined && <span aria-hidden="true"> {arrows}</span>}
        </span>
        <Tooltip content={split}>
          <button type="button" className={`${styles["rate-value"] ?? ""} ${styles["help"] ?? ""} mono`}>
            {/* No aria-label: its text would not match the moving digits (axe label-content-name-mismatch). */}
            <VisuallyHidden>{label} </VisuallyHidden>
            <AnimatedNumber value={total} format={bytesRate} duration={FAST_GLIDE_MS} />
          </button>
        </Tooltip>
      </div>
      <ProgressBar
        value={barFraction(total, scale) * 100}
        aria-label={label}
        height={6}
        animate={animate}
        sweepMs={FAST_GLIDE_MS}
      />
    </div>
  );
}

/** System stats: three rings (CPU, memory, disk) and two rate bars on V1's scales. No privacy. */
export function SystemBody({ source }: WidgetProps<"system">) {
  const animate = useSettings((s) => s.animateNumbers);
  const d = source.data;
  return (
    <div className={styles["root"]}>
      <div className={styles["rings"]}>
        <RingItem label="CPU" value={d.cpu_pct} animate={animate} />
        <RingItem label="Memory" value={d.ram_pct} animate={animate} />
        <RingItem label="Disk" value={d.disk_pct} tip={d.disk_path} animate={animate} />
      </div>
      <RateBar
        label="Network"
        arrows="↓↑"
        total={d.net.recv_bps + d.net.sent_bps}
        scale={NETWORK_BAR_SCALE}
        split={`↓ ${bytesRate(d.net.recv_bps)} · ↑ ${bytesRate(d.net.sent_bps)}`}
        animate={animate}
      />
      <RateBar
        label="Disk I/O"
        total={d.disk_io.read_bps + d.disk_io.write_bps}
        scale={DISK_BAR_SCALE}
        split={`read ${bytesRate(d.disk_io.read_bps)} · write ${bytesRate(d.disk_io.write_bps)}`}
        animate={animate}
      />
    </div>
  );
}
