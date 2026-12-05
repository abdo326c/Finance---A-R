import { api, clearApiCache } from './api';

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

export function getToken(): string | null {
  return localStorage.getItem('token');
}

export function clearAuthStorage(): void {
  clearApiCache();
  localStorage.removeItem('token');
  localStorage.removeItem('user_role');
  localStorage.removeItem('payments_role');
  localStorage.removeItem('username');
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

export function isTokenExpired(token: string): boolean {
  try {
    const payload = JSON.parse(atob(token.split('.')[1])) as { exp?: number };
    if (!payload.exp) return true;
    return payload.exp * 1000 < Date.now();
  } catch {
    return true;
  }
}

export function getUserRole(): UserRole {
  try {
    const storedRole = localStorage.getItem('user_role');
    if (storedRole) {
      return normalizeRole(storedRole);
    }
    const token = getToken();
    if (!token) return 'viewer';
    const payload = JSON.parse(atob(token.split('.')[1])) as { role?: string };
    if (payload.role) {
      return normalizeRole(payload.role);
    }
    return 'viewer';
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
