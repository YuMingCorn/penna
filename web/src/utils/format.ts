/** Human-readable token count formatting aligned with penna.utils.humanize.fmt_tokens_si. */

/**
 * Format a token count into compact uppercase SI notation (1 decimal place):
 * - `< 1,000`: exact integer string (e.g. `999`, `0`)
 * - `1,000..999,949`: `K` (e.g. `27049` -> `27.0K`)
 * - `999,950..999,949,999`: `M` (e.g. `2147538` -> `2.1M`)
 * - `>= 999,950,000`: `B` (e.g. `1_500_000_000` -> `1.5B`)
 *
 * Unit promotion checks the rounded tenths value so outputs never read `1000.0K` or `1000.0M`.
 */
export function formatTokensSI(count: number): string {
  const val = Number.isFinite(count) ? Math.trunc(count) : 0;
  const sign = val < 0 ? "-" : "";
  const mag = Math.abs(val);
  if (mag < 1_000) {
    return `${sign}${mag}`;
  }
  const kTenths = Math.floor((mag + 50) / 100);
  if (kTenths < 10_000) {
    return `${sign}${Math.floor(kTenths / 10)}.${kTenths % 10}K`;
  }
  const mTenths = Math.floor((mag + 50_000) / 100_000);
  if (mTenths < 10_000) {
    return `${sign}${Math.floor(mTenths / 10)}.${mTenths % 10}M`;
  }
  const bTenths = Math.floor((mag + 50_000_000) / 100_000_000);
  return `${sign}${Math.floor(bTenths / 10)}.${bTenths % 10}B`;
}

/** Format a token count with exact US thousands separators for hover tooltips. */
export function formatTokensExact(count: number): string {
  const val = Number.isFinite(count) ? Math.trunc(count) : 0;
  return val.toLocaleString("en-US");
}
