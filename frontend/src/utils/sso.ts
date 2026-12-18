import { api } from './api';
import { COOKIE_SESSION_HEADERS, getToken, isTokenExpired, storeSession, type SessionResponse } from './auth';
import { canAccessWorkspace, setActiveWorkspace } from './workspace';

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

/** Asked when a handoff link would replace the account signed in here. */
export type ConfirmAccountSwitch = (currentEmail: string, incomingEmail: string) => Promise<boolean>;

/** The account signed in here right now, if any. */
function currentSignedInEmail(): string | null {
  const marker = getToken();
  if (!marker || isTokenExpired(marker)) return null;
  const email = (localStorage.getItem('username') || '').trim().toLowerCase();
  return email || null;
}

/**
 * Signs in with a handoff ticket from Student Payments. When someone else is already
 * signed in here, the ticket's account is looked up first (without using the ticket)
 * and the switch happens only if `confirmSwitch` agrees, so a link sent by another
 * person cannot silently swap the session.
 */
export async function exchangeIncomingSsoTicket(confirmSwitch?: ConfirmAccountSwitch): Promise<boolean> {
  if (_pendingExchange) return _pendingExchange;
  const ticket = extractSsoTicketFromHash();
  if (!ticket) return false;

  _pendingExchange = (async () => {
    try {
      const current = currentSignedInEmail();
      if (current) {
        const peek = await api.post<{ email: string }>('/api/auth/sso/peek', { ticket });
        const incoming = String(peek.data?.email || '').trim().toLowerCase();
        if (!incoming) return false;
        if (incoming !== current) {
          const ok = confirmSwitch ? await confirmSwitch(current, incoming) : false;
          if (!ok) return false;
        }
      }
      const res = await api.post<SessionResponse>(
        '/api/auth/sso/exchange',
        { ticket },
        { headers: COOKIE_SESSION_HEADERS },
      );
      if (res.data?.expires_at) {
        storeSession(res.data);
        try {
          const reqWs = new URLSearchParams(window.location.search).get('workspace')?.trim().toLowerCase();
          if ((reqWs === 'pg' || reqWs === 'ug') && canAccessWorkspace(reqWs)) {
            setActiveWorkspace(reqWs);
          }
        } catch {
          // ignore invalid query strings
        }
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

export type FawryHandoffTarget =
  | number
  | string
  | {
      studentId?: number | string;
      paymentRef?: string;
      paymentSource?: 'fawry' | 'bm' | string;
      /** A Student Payments page such as "#settlement" or "#import-history". */
      route?: string;
    };

export async function switchToFawryApp(target?: FawryHandoffTarget): Promise<void> {
  const res = await api.post<{ ticket: string; target_url?: string }>('/api/auth/sso/issue', {});
  const ticket = res.data?.ticket;
  const baseUrl = (res.data?.target_url || DEFAULT_FAWRY_URL).trim().replace(/\/+$/, '');
  if (!baseUrl) {
    throw new Error('FAWRY_APP_URL is not configured on the backend (or VITE_FAWRY_APP_URL in frontend).');
  }
  if (!ticket) {
    throw new Error('Failed to issue SSO handoff ticket.');
  }

  let hash = `#sso=${encodeURIComponent(ticket)}`;
  if (target && typeof target === 'object') {
    const paymentRef = String(target.paymentRef || '').trim();
    const paymentSource = String(target.paymentSource || 'fawry').trim().toLowerCase();
    const route = String(target.route || '').trim().replace(/^#/, '');
    if (route && /^[a-z0-9-]+$/i.test(route)) {
      hash = `#${route}?sso=${encodeURIComponent(ticket)}`;
    } else if (paymentRef) {
      const route = paymentSource === 'bm' ? 'foreign-transactions' : 'transactions';
      hash = `#${route}?ref=${encodeURIComponent(paymentRef)}&sso=${encodeURIComponent(ticket)}`;
    } else if (target.studentId !== undefined && target.studentId !== null && String(target.studentId).trim()) {
      hash = `#student-master?student=${encodeURIComponent(String(target.studentId).trim())}&sso=${encodeURIComponent(ticket)}`;
    }
  } else if (target !== undefined && target !== null && String(target).trim()) {
    hash = `#student-master?student=${encodeURIComponent(String(target).trim())}&sso=${encodeURIComponent(ticket)}`;
  }
  window.location.href = `${baseUrl}/${hash}`;
}
