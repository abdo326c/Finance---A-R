export type UserRole = 'Admin' | 'Editor' | 'Viewer';

export function getToken(): string | null {
  return localStorage.getItem('token');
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
