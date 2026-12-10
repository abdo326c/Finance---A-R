import type { InternalAxiosRequestConfig } from 'axios';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { api, BULK_TIMEOUT_MS, DIRECT_API_BASE_URL, forgetDirectTicket } from './api';

type Seen = { url?: string; baseURL?: string; auth?: string; client?: string };

describe('api client', () => {
  let seen: Seen[];
  let ticketCalls: number;
  const realAdapter = api.defaults.adapter;

  beforeEach(() => {
    seen = [];
    ticketCalls = 0;
    forgetDirectTicket();
    api.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
      seen.push({
        url: config.url,
        baseURL: config.baseURL,
        auth: config.headers?.Authorization as string | undefined,
        client: config.headers?.['X-AR-Client'] as string | undefined,
      });
      const data = config.url === '/api/auth/direct-ticket'
        ? (ticketCalls += 1, { ticket: `ticket-${ticketCalls}`, expires_in: 600 })
        : { ok: true };
      return { data, status: 200, statusText: 'OK', headers: {}, config };
    };
  });

  afterEach(() => {
    api.defaults.adapter = realAdapter;
    localStorage.clear();
  });

  it('sends normal calls to its own origin with the app header and no token', async () => {
    localStorage.setItem('token', 'old-token-from-before-cookies');
    await api.get('/api/students');
    expect(seen).toEqual([{ url: '/api/students', baseURL: '', auth: undefined, client: '1' }]);
  });

  it('sends long calls straight to the API with one cached ticket', async () => {
    expect(DIRECT_API_BASE_URL).toBe('http://127.0.0.1:8000');
    await api.post('/api/bulk/upload', {}, { timeout: BULK_TIMEOUT_MS });
    await api.post('/api/bulk/upload', {}, { timeout: BULK_TIMEOUT_MS });

    expect(ticketCalls).toBe(1);
    const ticketReq = seen.find(s => s.url === '/api/auth/direct-ticket');
    expect(ticketReq).toMatchObject({ baseURL: '', auth: undefined, client: '1' });
    const uploads = seen.filter(s => s.url === '/api/bulk/upload');
    expect(uploads).toHaveLength(2);
    for (const u of uploads) {
      expect(u).toMatchObject({ baseURL: DIRECT_API_BASE_URL, auth: 'Bearer ticket-1', client: '1' });
    }
  });
});
