import { api } from './api';
import { normalizeAppRole, normalizeRole } from './auth';

const DEFAULT_FAWRY_URL = (import.meta.env.VITE_FAWRY_APP_URL as string | undefined) || '';

export function extractSsoTicketFromHash(): string | null {
  try {
    const rawHash = window.location.hash || '';
    if (!rawHash) return null;
    const clean = rawHash.replace(/^#/, '');
    const params = new URLSearchParams(clean);
    const ticket = params.get('sso');
    if (!ticket) return null;

    params.delete('sso');
    const remaining = params.toString();
    const nextUrl = `${window.location.pathname}${window.location.search}${remaining ? `#${remaining}` : ''}`;
    window.history.replaceState(null, '', nextUrl);
    return ticket;
  } catch {
    return null;
  }
}

let _pendingExchange: Promise<boolean> | null = null;

export async function exchangeIncomingSsoTicket(): Promise<boolean> {
  if (_pendingExchange) return _pendingExchange;
  const ticket = extractSsoTicketFromHash();
  if (!ticket) return false;

  _pendingExchange = (async () => {
    try {
      const res = await api.post<{
        access_token: string;
        user_role: string;
        payments_role?: string;
        username: string;
      }>('/api/auth/sso/exchange', { ticket });
      if (res.data?.access_token) {
        localStorage.setItem('token', res.data.access_token);
        localStorage.setItem('user_role', normalizeRole(res.data.user_role));
        if (res.data.payments_role) {
          localStorage.setItem('payments_role', normalizeAppRole(res.data.payments_role));
        }
        localStorage.setItem('username', res.data.username);
        return true;
      }
      return false;
    } catch {
      return false;
    } finally {
      _pendingExchange = null;
    }
  })();

  return _pendingExchange;
}

export async function switchToFawryApp(studentId?: number | string): Promise<void> {
  const res = await api.post<{ ticket: string; target_url?: string }>('/api/auth/sso/issue', {});
  const ticket = res.data?.ticket;
  const baseUrl = (res.data?.target_url || DEFAULT_FAWRY_URL).trim().replace(/\/+$/, '');
  if (!baseUrl) {
    throw new Error('FAWRY_APP_URL is not configured on the backend (or VITE_FAWRY_APP_URL in frontend).');
  }
  if (!ticket) {
    throw new Error('Failed to issue SSO handoff ticket.');
  }

  const hash = studentId
    ? `#student-master?student=${encodeURIComponent(String(studentId))}&sso=${encodeURIComponent(ticket)}`
    : `#sso=${encodeURIComponent(ticket)}`;
  window.location.href = `${baseUrl}/${hash}`;
}
