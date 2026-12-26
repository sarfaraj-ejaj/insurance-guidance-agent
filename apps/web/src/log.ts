// The only place in src/ that may call console.*. Logs event names, ids and codes, never text:
// every field is checked against a strict pattern and dropped if it does not match, so a question,
// quote, phone number or server sentence cannot reach the console by accident (AGENTS rule 7).

export type LogFields = { status?: number; code?: string; requestId?: string; route?: string; ms?: number };

const EVENT = /^[a-z0-9_.]{1,40}$/;
const CODE = /^[a-z0-9_]{1,40}$/;
const REQUEST_ID = /^[A-Za-z0-9._-]{1,128}$/;
const ROUTE = /^[A-Za-z0-9/_.-]{1,100}$/;

let verbose = false;
let sink: (line: string) => void = (line) => console.info(line);

/** Production builds leave this false; main.ts turns it on for localhost only. */
export function setLogVerbose(on: boolean): void {
  verbose = on;
}

export function setLogSink(fn: (line: string) => void): void {
  sink = fn;
}

export function log(event: string, fields: LogFields = {}): void {
  if (!verbose) return;
  const parts = [EVENT.test(event) ? event : "invalid_event"];
  if (typeof fields.status === "number" && Number.isInteger(fields.status)) parts.push(`status=${fields.status}`);
  if (typeof fields.code === "string" && CODE.test(fields.code)) parts.push(`code=${fields.code}`);
  if (typeof fields.requestId === "string" && REQUEST_ID.test(fields.requestId)) parts.push(`request_id=${fields.requestId}`);
  if (typeof fields.route === "string" && ROUTE.test(fields.route)) parts.push(`route=${fields.route}`);
  if (typeof fields.ms === "number" && Number.isFinite(fields.ms)) parts.push(`ms=${Math.round(fields.ms)}`);
  sink(parts.join(" "));
}
