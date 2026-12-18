import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./api', () => ({ api: { post: vi.fn() } }));
vi.mock('./auth', async (orig) => ({ ...(await orig<object>()), storeSession: vi.fn() }));

const { api } = await import('./api');
const { exchangeIncomingSsoTicket } = await import('./sso');
const post = vi.mocked(api.post);

function signedInAs(email: string | null) {
  localStorage.clear();
  if (email) {
    localStorage.setItem('session_expires_at', String(Date.now() + 3_600_000));
    localStorage.setItem('username', email);
  }
}

function arriveWithTicket() {
  window.history.replaceState(null, '', '/dashboard#sso=ticket-123');
}

describe('incoming handoff ticket', () => {
  beforeEach(() => {
    post.mockReset().mockImplementation(async (url: string) => {
      if (url === '/api/auth/sso/peek') return { data: { email: 'other@nu.edu.eg' } } as never;
      return { data: { expires_at: Date.now() + 1000, username: 'other@nu.edu.eg' } } as never;
    });
  });

  it('signs in directly when nobody is signed in here', async () => {
    signedInAs(null);
    arriveWithTicket();
    const confirm = vi.fn();
    expect(await exchangeIncomingSsoTicket(confirm)).toBe(true);
    expect(confirm).not.toHaveBeenCalled();
    expect(post.mock.calls.map((c) => c[0])).toEqual(['/api/auth/sso/exchange']);
    expect(window.location.hash).toBe('');
  });

  it('asks before replacing a different signed-in account, and keeps it when declined', async () => {
    signedInAs('me@nu.edu.eg');
    arriveWithTicket();
    const confirm = vi.fn().mockResolvedValue(false);
    expect(await exchangeIncomingSsoTicket(confirm)).toBe(false);
    expect(confirm).toHaveBeenCalledWith('me@nu.edu.eg', 'other@nu.edu.eg');
    expect(post.mock.calls.map((c) => c[0])).toEqual(['/api/auth/sso/peek']);
    expect(localStorage.getItem('username')).toBe('me@nu.edu.eg');
  });

  it('switches when the person agrees', async () => {
    signedInAs('me@nu.edu.eg');
    arriveWithTicket();
    const confirm = vi.fn().mockResolvedValue(true);
    expect(await exchangeIncomingSsoTicket(confirm)).toBe(true);
    expect(post.mock.calls.map((c) => c[0])).toEqual(['/api/auth/sso/peek', '/api/auth/sso/exchange']);
  });

  it('does not ask when the ticket is for the same person', async () => {
    signedInAs('other@nu.edu.eg');
    arriveWithTicket();
    const confirm = vi.fn();
    expect(await exchangeIncomingSsoTicket(confirm)).toBe(true);
    expect(confirm).not.toHaveBeenCalled();
  });

  it('never switches without a way to ask', async () => {
    signedInAs('me@nu.edu.eg');
    arriveWithTicket();
    expect(await exchangeIncomingSsoTicket()).toBe(false);
    expect(post.mock.calls.map((c) => c[0])).toEqual(['/api/auth/sso/peek']);
  });
});
