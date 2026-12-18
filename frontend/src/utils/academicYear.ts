/**
 * Fallbacks for the academic period, used only until the server's active
 * year/term (lookups) has loaded. Derived from today's date so they never go
 * stale the way hard-coded years did.
 *
 * The academic year starts in September: Dec 2026 -> "2026/2027", Mar 2027 -> "2026/2027".
 */
export function currentAcademicYear(today: Date = new Date()): string {
  const y = today.getFullYear();
  const start = today.getMonth() >= 8 ? y : y - 1;
  return `${start}/${start + 1}`;
}

/** Term for a date: Sep–Jan Fall, Feb–May Spring, Jun–Aug Summer. */
export function currentTerm(today: Date = new Date()): string {
  const m = today.getMonth();
  if (m >= 8 || m === 0) return 'Fall';
  if (m <= 4) return 'Spring';
  return 'Summer';
}

/** Calendar year used for transaction years. */
export function currentTxYear(today: Date = new Date()): number {
  return today.getFullYear();
}

