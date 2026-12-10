import { api, clearApiCache, forgetDirectTicket, SESSION_KEYS } from './api';

export type UserRole = 'admin' | 'accountant' | 'operator' | 'viewer';
export type AppRole = UserRole | 'none';

const ROLE_LABELS: Record<AppRole, string> = {
  admin: 'Admin',
  accountant: 'Accountant',
  operator: 'Operator',
  viewer: 'Viewer',
  none: 'No Access',
};

export function normalizeRole(raw?: string | null): UserRole {
  const r = String(raw || '').trim().toLowerCase();
  if (r === 'admin') return 'admin';
  if (r === 'accountant') return 'accountant';
  if (r === 'operator' || r === 'editor') return 'operator';
  return 'viewer';
}

export function normalizeAppRole(raw?: string | null): AppRole {
  const r = String(raw || '').trim().toLowerCase();
  if (r === 'none') return 'none';
  if (r === 'admin') return 'admin';
  if (r === 'accountant') return 'accountant';
  if (r === 'operator' || r === 'editor') return 'operator';
  return 'viewer';
}

export function formatRoleLabel(role: AppRole): string {
  return ROLE_LABELS[role] ?? 'Viewer';
}

export interface SessionResponse {
  user_role: string;
  payments_role?: string | null;
  username: string;
  /** Unix seconds, when the session cookie expires. */
  expires_at?: number | null;
}

/** Header that asks the API to put the session in its httpOnly cookie. */
export const COOKIE_SESSION_HEADERS = { 'X-AR-Session': 'cookie' } as const;

/** Remember who is signed in and until when. The token itself stays in the cookie. */
export function storeSession(data: SessionResponse): void {
  localStorage.removeItem('token'); // tokens are no longer kept in page storage
  if (data.expires_at) localStorage.setItem('session_expires_at', String(data.expires_at * 1000));
  localStorage.setItem('user_role', normalizeRole(data.user_role));
  if (data.payments_role) {
    localStorage.setItem('payments_role', normalizeAppRole(data.payments_role));
  }
  localStorage.setItem('username', data.username);
}

/**
 * The session marker: when the cookie session ends (ms since epoch), or null when
 * signed out. Not a credential. (Named getToken for the callers that predate the
 * cookie; isTokenExpired takes this marker.)
 */
export function getToken(): string | null {
  return localStorage.getItem('session_expires_at');
}

export function clearAuthStorage(): void {
  clearApiCache();
  forgetDirectTicket();
  SESSION_KEYS.forEach((k) => localStorage.removeItem(k));
}

export async function logoutSession(): Promise<void> {
  const token = getToken();
  try {
    if (token && !isTokenExpired(token)) {
      await api.post('/api/auth/logout', undefined, { timeout: 4000 });
    }
  } catch {
    // Best-effort revocation; local session is always cleared
  } finally {
    clearAuthStorage();
  }
}

/** True when the session marker from getToken() is missing, unreadable or past. */
export function isTokenExpired(marker: string): boolean {
  const expiresAt = Number(marker);
  return !Number.isFinite(expiresAt) || expiresAt <= Date.now();
}

export function getUserRole(): UserRole {
  try {
    return normalizeRole(localStorage.getItem('user_role'));
  } catch {
    return 'viewer';
  }
}

export function isAdmin(): boolean {
  return getUserRole() === 'admin';
}

export function isAccountantOrAdmin(): boolean {
  const role = getUserRole();
  return role === 'admin' || role === 'accountant';
}

export function isEditorOrAdmin(): boolean {
  const role = getUserRole();
  return role === 'admin' || role === 'accountant' || role === 'operator';
}

export function getPaymentsRole(): AppRole {
  const raw = localStorage.getItem('payments_role');
  if (raw) {
    return normalizeAppRole(raw);
  }
  return getUserRole();
}

export function hasPaymentsAccess(): boolean {
  return getPaymentsRole() !== 'none';
}
