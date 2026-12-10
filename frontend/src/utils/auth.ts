import { api, clearApiCache, forgetDirectTicket, SESSION_KEYS } from './api';
import { getActiveWorkspace, resolveAllowedWorkspace, setActiveWorkspace, type WorkspaceId } from './workspace';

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
  ar_role?: string | null;
  pg_role?: string | null;
  ug_role?: string | null;
  payments_role?: string | null;
  available_workspaces?: string[] | null;
  ug_configured?: boolean | null;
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
  const arRole = normalizeAppRole(data.ar_role ?? data.user_role);
  const pgRole = normalizeAppRole(data.pg_role ?? arRole);
  const ugRole = normalizeAppRole(data.ug_role ?? arRole);
  localStorage.setItem('user_role', normalizeRole(arRole === 'none' ? (pgRole !== 'none' ? pgRole : ugRole) : arRole));
  localStorage.setItem('pg_role', pgRole);
  localStorage.setItem('ug_role', ugRole);
  if (typeof data.ug_configured === 'boolean') {
    localStorage.setItem('ug_configured', data.ug_configured ? '1' : '0');
  }
  if (data.payments_role) {
    localStorage.setItem('payments_role', normalizeAppRole(data.payments_role));
  }
  localStorage.setItem('username', data.username);

  const preferred = getActiveWorkspace();
  const allowed = resolveAllowedWorkspace(preferred, pgRole, ugRole);
  if (allowed !== preferred) {
    setActiveWorkspace(allowed);
  }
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

export function getPgRole(): AppRole {
  try {
    const raw = localStorage.getItem('pg_role');
    if (raw) return normalizeAppRole(raw);
    return normalizeAppRole(localStorage.getItem('user_role'));
  } catch {
    return 'viewer';
  }
}

export function getUgRole(): AppRole {
  try {
    const raw = localStorage.getItem('ug_role');
    if (raw) return normalizeAppRole(raw);
    return normalizeAppRole(localStorage.getItem('user_role'));
  } catch {
    return 'viewer';
  }
}

export function getAvailableWorkspaces(): WorkspaceId[] {
  const list: WorkspaceId[] = [];
  if (getPgRole() !== 'none') list.push('pg');
  if (getUgRole() !== 'none') list.push('ug');
  return list.length > 0 ? list : ['pg'];
}

export function isUgConfigured(): boolean {
  try {
    return localStorage.getItem('ug_configured') !== '0';
  } catch {
    return true;
  }
}

export function getUserRole(): UserRole {
  try {
    const ws = getActiveWorkspace();
    const wsRole = ws === 'ug' ? getUgRole() : getPgRole();
    if (wsRole !== 'none') {
      return normalizeRole(wsRole);
    }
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
