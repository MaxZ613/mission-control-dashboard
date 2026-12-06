import { STREAM_KEYS } from "@/api/schemas";
import { useSource, useStreamStatus } from "@/api/useSource";

function Row({ name }: { name: (typeof STREAM_KEYS)[number] }) {
  const source = useSource(name);
  return <>{`${name} v${String(source.version ?? "-")} ${source.status}\n`}</>;
}

/** Dev-only read-out of the stream (App renders it for `?debug=stream` when `import.meta.env.DEV`); the e2e specs read it. */
export function StreamDebug() {
  const status = useStreamStatus();
  return (
    <pre data-testid="stream-debug">
      {`stream ${status}\n`}
      {STREAM_KEYS.map((key) => (
        <Row key={key} name={key} />
      ))}
    </pre>
  );
}
