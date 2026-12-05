import axios, { type AxiosRequestConfig } from 'axios';

export const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8000';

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

function buildCacheKey(url: string, config?: AxiosRequestConfig): string {
  const params = config?.params ? JSON.stringify(config.params) : '';
  return `${url}::${params}`;
}

export const BULK_TIMEOUT_MS = 300_000;

export const api = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30_000,
});

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  config.headers = config.headers ?? {};
  config.headers['X-AR-Client'] = '1';
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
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
      localStorage.removeItem('token');
      localStorage.removeItem('user_role');
      localStorage.removeItem('username');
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
