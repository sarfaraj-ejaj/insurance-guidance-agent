// Light format checks only; the server is the authority. A number or code is never logged or stored.

/** An Indian mobile number as +91XXXXXXXXXX, or null when it does not look like one. */
export function normalisePhone(raw: string): string | null {
  const digits = raw.replace(/[\s\-().]/g, "");
  const m = /^(?:\+91|91|0)?([6-9]\d{9})$/.exec(digits);
  return m?.[1] ? `+91${m[1]}` : null;
}

export function normaliseCode(raw: string): string | null {
  const digits = raw.replace(/[\s-]/g, "");
  return /^\d{6}$/.test(digits) ? digits : null;
}
