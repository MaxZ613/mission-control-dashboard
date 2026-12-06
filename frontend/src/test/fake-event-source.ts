import type { EventSourceLike } from "@/api/stream";

/** A hand-driven EventSource for unit tests: the test opens, sends, errors and closes it; nothing is automatic. */
export class FakeEventSource implements EventSourceLike {
  static instances: FakeEventSource[] = [];
  static reset(): void {
    FakeEventSource.instances = [];
  }
  static get latest(): FakeEventSource {
    const last = FakeEventSource.instances.at(-1);
    if (last === undefined) throw new Error("no FakeEventSource was created");
    return last;
  }

  readyState = 0; // CONNECTING
  closed = false;
  private readonly listeners = new Map<string, ((event: Event) => void)[]>();

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }

  private dispatch(event: Event): void {
    for (const listener of this.listeners.get(event.type) ?? []) listener(event);
  }

  /** The connection (re)opened: readyState OPEN and an `open` event. */
  open(): void {
    this.readyState = 1;
    this.dispatch(new Event("open"));
  }

  /** A server event for `key`. `data` may be a ready JSON string (to send junk) or an object. */
  send(key: string, data: unknown): void {
    this.dispatch(new MessageEvent(key, { data: typeof data === "string" ? data : JSON.stringify(data) }));
  }

  /** A server event whose `data` is exactly `data` (any type), for payloads that are not text. */
  sendRaw(key: string, data: unknown): void {
    this.dispatch(new MessageEvent(key, { data }));
  }

  /** The connection dropped. By default the browser keeps retrying (CONNECTING); `closed` makes it give up (CLOSED). */
  fail(options: { closed?: boolean } = {}): void {
    this.readyState = options.closed === true ? 2 : 0;
    this.dispatch(new Event("error"));
  }
}
