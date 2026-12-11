import axios, { type AxiosRequestConfig } from 'axios';
import { getActiveWorkspace, WORKSPACE_CHANGE_EVENT } from './workspace';

/**
 * The app calls the API on its own origin: Vercel proxies /api to Cloud Run
 * (and Vite does the same in development), so the httpOnly session cookie is
 * first-party and page scripts never hold the token.
 *
 * Vercel's proxy gives up after 120 seconds, so calls allowed to run longer
 * (bulk uploads and the like, see BULK_TIMEOUT_MS) go straight to Cloud Run
 * at DIRECT_API_BASE_URL with a 10-minute ticket kept only in memory.
 */
export const DIRECT_API_BASE_URL: string =
  import.meta.env.VITE_API_BASE_URL || (import.meta.env.DEV ? 'http://127.0.0.1:8000' : '');

/** Longer than this and a request skips the proxy (Vercel's limit is 120 s). */
export const PROXY_TIMEOUT_MS = 110_000;

/** Local markers of the signed-in user (no secrets: the token is in the cookie). */
export const SESSION_KEYS = [
  'session_expires_at',
  'user_role',
  'pg_role',
  'ug_role',
  'ug_configured',
  'payments_role',
  'username',
  'token',
] as const;

const RETRY_DELAYS_MS = [200, 600, 1400];
const WRITE_RETRY_DELAYS_MS = [350, 800, 1600];
const TRANSIENT_STATUSES = new Set([502, 503, 504]);

interface CacheEntry<T = unknown> {
  data: T;
  expiresAt: number;
}

const getCache = new Map<string, CacheEntry>();
const inflightGets = new Map<string, Promise<unknown>>();

export function clearApiCache(): void {
  getCache.clear();
  inflightGets.clear();
}

if (typeof window !== 'undefined') {
  window.addEventListener(WORKSPACE_CHANGE_EVENT, () => {
    clearApiCache();
  });
}

function buildCacheKey(url: string, config?: AxiosRequestConfig): string {
  const params = config?.params ? JSON.stringify(config.params) : '';
  return `${getActiveWorkspace()}::${url}::${params}`;
}

export const BULK_TIMEOUT_MS = 300_000;

export const api = axios.create({
  baseURL: '',
  timeout: 30_000,
});

let directTicket: { value: string; expiresAt: number } | null = null;
let directTicketRequest: Promise<string> | null = null;

export function forgetDirectTicket(): void {
  directTicket = null;
  directTicketRequest = null;
}

async function getDirectTicket(): Promise<string> {
  if (directTicket && directTicket.expiresAt - 60_000 > Date.now()) return directTicket.value;
  if (!directTicketRequest) {
    directTicketRequest = api
      .post<{ ticket: string; expires_in: number }>('/api/auth/direct-ticket', undefined, { timeout: 15_000 })
      .then((res) => {
        directTicket = { value: res.data.ticket, expiresAt: Date.now() + res.data.expires_in * 1000 };
        return res.data.ticket;
      })
      .finally(() => {
        directTicketRequest = null;
      });
  }
  return directTicketRequest;
}

api.interceptors.request.use(async (config) => {
  config.headers = config.headers ?? {};
  config.headers['X-AR-Client'] = '1';
  config.headers['X-AR-Workspace'] = getActiveWorkspace();
  const isLong = (config.timeout ?? 0) > PROXY_TIMEOUT_MS;
  if (isLong && DIRECT_API_BASE_URL && !config.url?.startsWith('http')) {
    config.baseURL = DIRECT_API_BASE_URL;
    config.headers.Authorization = `Bearer ${await getDirectTicket()}`;
  }
  return config;
});

api.interceptors.response.use(
  (response) => {
    const method = (response.config.method || 'get').toLowerCase();
    if (method !== 'get' && method !== 'head') {
      clearApiCache();
    }
    return response;
  },
  async (error) => {
    if (!axios.isAxiosError(error)) {
      return Promise.reject(error);
    }

    if (axios.isCancel(error) || error.code === 'ERR_CANCELED') {
      return Promise.reject(error);
    }

    if (error.response?.status === 401) {
      clearApiCache();
      forgetDirectTicket();
      SESSION_KEYS.forEach((k) => localStorage.removeItem(k));
      if (window.location.pathname !== '/login') {
        window.location.href = '/login';
      }
      return Promise.reject(error);
    }

    const cfg = error.config as (AxiosRequestConfig & { __retryCount?: number }) | undefined;
    const method = (cfg?.method || 'get').toLowerCase();
    const retryCount = cfg?.__retryCount ?? 0;
    const status = error.response?.status;
    const headers = error.response?.headers as Record<string, string | undefined> | undefined;
    const detail = String((error.response?.data as { detail?: string } | undefined)?.detail || '');
    const isRetryableDbLock =
      status === 503 &&
      (headers?.['x-db-retryable'] === '1' || detail.toLowerCase().includes('temporarily busy'));
    const isTransient = !error.response || TRANSIENT_STATUSES.has(status ?? 0);

    // Safe to retry writes ONLY when the backend explicitly rolled back on a DB lock
    if (cfg && isRetryableDbLock && retryCount < WRITE_RETRY_DELAYS_MS.length) {
      cfg.__retryCount = retryCount + 1;
      const jitter = Math.floor(Math.random() * 120);
      await new Promise((resolve) => setTimeout(resolve, WRITE_RETRY_DELAYS_MS[retryCount] + jitter));
      return api.request(cfg);
    }

    // Retry idempotent GET requests on generic transient errors/timeouts
    if (cfg && method === 'get' && isTransient && retryCount < RETRY_DELAYS_MS.length) {
      cfg.__retryCount = retryCount + 1;
      const jitter = Math.floor(Math.random() * 80);
      await new Promise((resolve) => setTimeout(resolve, RETRY_DELAYS_MS[retryCount] + jitter));
      return api.request(cfg);
    }

    return Promise.reject(error);
  }
);

/**
 * Cached GET with in-flight request deduplication and TTL (invalidated automatically on writes).
 */
export async function cachedGet<T>(
  url: string,
  config?: AxiosRequestConfig,
  ttlMs: number = 30_000
): Promise<T> {
  const key = buildCacheKey(url, config);
  const now = Date.now();
  const hit = getCache.get(key) as CacheEntry<T> | undefined;
  if (hit && hit.expiresAt > now) {
    return hit.data;
  }

  const inflight = inflightGets.get(key) as Promise<T> | undefined;
  if (inflight && !config?.signal) {
    return inflight;
  }

  const req = api
    .get<T>(url, config)
    .then((res) => {
      getCache.set(key, { data: res.data, expiresAt: Date.now() + ttlMs });
      return res.data;
    })
    .finally(() => {
      inflightGets.delete(key);
    });

  if (!config?.signal) {
    inflightGets.set(key, req);
  }
  return req;
}
