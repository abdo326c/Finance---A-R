import { api, clearApiCache } from './api';

export type UserRole = 'Admin' | 'Editor' | 'Viewer';

export function getToken(): string | null {
  return localStorage.getItem('token');
}

export function clearAuthStorage(): void {
  clearApiCache();
  localStorage.removeItem('token');
  localStorage.removeItem('user_role');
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
    if (storedRole === 'Admin' || storedRole === 'Editor' || storedRole === 'Viewer') {
      return storedRole;
    }
    const token = getToken();
    if (!token) return 'Viewer';
    const payload = JSON.parse(atob(token.split('.')[1])) as { role?: string };
    if (payload.role === 'Admin' || payload.role === 'Editor' || payload.role === 'Viewer') {
      return payload.role;
    }
    return 'Viewer';
  } catch {
    return 'Viewer';
  }
}

export function isAdmin(): boolean {
  return getUserRole() === 'Admin';
}

export function isEditorOrAdmin(): boolean {
  const role = getUserRole();
  return role === 'Admin' || role === 'Editor';
}
