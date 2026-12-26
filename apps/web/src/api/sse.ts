// Server-sent events over fetch. Chat uses only three events: `stage`, `final` and `error`.
import type { ChatResponse, Stage, StageOrUnknown } from "./types.js";

export type SseEvent = { event: string; data: string };

/** Incremental parser (WHATWG rules): LF, CRLF and CR line ends, comments, multi-line data. An event is
 *  dispatched only by its blank line, so a stream cut in the middle of an event yields nothing. */
export class SseParser {
  private buf = "";
  private event = "";
  private data: string[] = [];
  private hasData = false;

  push(text: string): SseEvent[] {
    this.buf += text;
    // A trailing CR may be the first half of CRLF: keep it until the next chunk.
    const hold = this.buf.endsWith("\r") ? "\r" : "";
    const work = hold ? this.buf.slice(0, -1) : this.buf;
    const lines = work.split(/\r\n|\n|\r/);
    this.buf = (lines.pop() ?? "") + hold;
    const out: SseEvent[] = [];
    for (const line of lines) {
      if (line === "") {
        if (this.hasData) out.push({ event: this.event === "" ? "message" : this.event, data: this.data.join("\n") });
        this.event = "";
        this.data = [];
        this.hasData = false;
      } else if (!line.startsWith(":")) {
        const i = line.indexOf(":");
        const field = i < 0 ? line : line.slice(0, i);
        let value = i < 0 ? "" : line.slice(i + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "event") this.event = value;
        else if (field === "data") {
          this.data.push(value);
          this.hasData = true;
        }
      }
    }
    return out;
  }
}

/** Decode a response body into events. UTF-8 split between chunks is handled by the decoder. */
export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<SseEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SseParser();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      for (const ev of parser.push(decoder.decode(value, { stream: true }))) yield ev;
    }
    for (const ev of parser.push(decoder.decode())) yield ev;
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

export type StreamMessage =
  | { kind: "stage"; stage: StageOrUnknown }
  | { kind: "final"; response: ChatResponse }
  | { kind: "error"; code: string; status: number; detail: string }
  | { kind: "malformed" }
  | { kind: "ignored" };

const STAGES: ReadonlySet<string> = new Set<Stage>(["classifying", "retrieving", "analysing", "verifying", "composing"]);

function parse(data: string): unknown {
  try {
    return JSON.parse(data) as unknown;
  } catch {
    return undefined;
  }
}

export function isChatResponse(x: unknown): x is ChatResponse {
  if (typeof x !== "object" || x === null) return false;
  const r = x as Record<string, unknown>;
  return typeof r["behaviour"] === "string" && typeof r["message"] === "string" && typeof r["disclaimer"] === "string" && typeof r["request_id"] === "string" && "answer" in r;
}

export function interpretEvent(ev: SseEvent): StreamMessage {
  const body = parse(ev.data);
  if (ev.event === "stage") {
    if (typeof body !== "object" || body === null) return { kind: "ignored" };
    const s = (body as { stage?: unknown }).stage;
    return { kind: "stage", stage: typeof s === "string" && STAGES.has(s) ? (s as Stage) : "unknown" };
  }
  if (ev.event === "final") return isChatResponse(body) ? { kind: "final", response: body } : { kind: "malformed" };
  if (ev.event === "error") {
    if (typeof body !== "object" || body === null) return { kind: "malformed" };
    const e = body as Record<string, unknown>;
    return typeof e["code"] === "string" && typeof e["status"] === "number" && typeof e["detail"] === "string"
      ? { kind: "error", code: e["code"], status: e["status"], detail: e["detail"] }
      : { kind: "malformed" };
  }
  return { kind: "ignored" };
}
