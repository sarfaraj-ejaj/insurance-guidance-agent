/** A decimal string as rupees with Indian grouping. String work only: no float ever touches money. */
export function rupees(value: string): string {
  const [whole = "", paise = ""] = value.split(".");
  const tail = whole.slice(-3);
  const head = whole.slice(0, -3).replace(/\B(?=(\d\d)+$)/g, ",");
  const cents = paise.padEnd(2, "0");
  return `₹${head === "" ? tail : `${head},${tail}`}${cents === "00" ? "" : `.${cents}`}`;
}
