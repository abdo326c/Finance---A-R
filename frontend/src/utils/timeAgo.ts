/** "5 min ago", "3 h ago", "2 days ago", then a date. Times without a zone are UTC. */
export function timeAgo(iso: string, now = Date.now()): string {
  const raw = String(iso || '');
  const hasZone = /[zZ]|[+-]\d\d:?\d\d$/.test(raw);
  const t = new Date(raw.replace(' ', 'T') + (hasZone ? '' : 'Z')).getTime();
  if (!Number.isFinite(t)) return '';
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 60) return 'just now';
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h} h ago`;
  const d = Math.round(h / 24);
  if (d < 7) return `${d} day${d === 1 ? '' : 's'} ago`;
  return new Date(t).toLocaleDateString(undefined, { dateStyle: 'medium' });
}
