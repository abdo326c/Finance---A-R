import { fireEvent, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NotificationBell, { type AppNotification } from './NotificationBell';
import { renderWithProviders } from '../test/renderWithProviders';
import { timeAgo } from '../utils/timeAgo';

vi.mock('../utils/api', () => ({ api: { get: vi.fn(), post: vi.fn() } }));
vi.mock('../utils/sso', () => ({ switchToFawryApp: vi.fn() }));
vi.mock('../utils/auth', async (orig) => ({ ...(await orig<object>()), hasPaymentsAccess: () => true }));

const { api } = await import('../utils/api');
const { switchToFawryApp } = await import('../utils/sso');
const apiGet = vi.mocked(api.get);
const apiPost = vi.mocked(api.post);

const items: AppNotification[] = [
  {
    id: 12, created_at: new Date().toISOString(), category: 'import', severity: 'error',
    title: 'Import failed: orders.csv', body: '0 of 40 record(s) saved.', link_app: 'payments',
    link_path: '#import-history', unread: true,
  },
  {
    id: 11, created_at: new Date().toISOString(), category: 'daily_check', severity: 'warning',
    title: 'Daily Fawry check found gaps', link_app: 'ar', link_path: '/reconciliation?workspace=pg', unread: true,
  },
  { id: 10, created_at: new Date().toISOString(), category: 'job', severity: 'info', title: 'Old news', unread: false },
];

describe('NotificationBell', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: { items, unread_count: 2, last_seen_id: 10 } } as never);
    apiPost.mockReset().mockResolvedValue({ data: { last_seen_id: 12 } } as never);
    vi.mocked(switchToFawryApp).mockReset().mockResolvedValue();
  });

  it('shows the unread count, lists items and marks them read when opened', async () => {
    renderWithProviders(<NotificationBell />);
    const bell = await screen.findByRole('button', { name: 'Notifications (2 new)' });
    fireEvent.click(bell);
    expect(await screen.findByText('Import failed: orders.csv')).toBeInTheDocument();
    expect(screen.getByText('Daily Fawry check found gaps')).toBeInTheDocument();
    expect(screen.getByText(/opens Student Payments/)).toBeInTheDocument();
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/api/notifications/seen', { up_to_id: 12 }));
    expect(await screen.findByRole('button', { name: 'Notifications' })).toBeInTheDocument();
  });

  it('opens Student Payments items in that app', async () => {
    renderWithProviders(<NotificationBell />);
    fireEvent.click(await screen.findByRole('button', { name: /notifications/i }));
    fireEvent.click(await screen.findByText('Import failed: orders.csv'));
    await waitFor(() => expect(switchToFawryApp).toHaveBeenCalledWith({ route: '#import-history' }));
  });

  it('says so when the list cannot be loaded', async () => {
    apiGet.mockRejectedValue(new Error('down'));
    renderWithProviders(<NotificationBell />);
    fireEvent.click(await screen.findByRole('button', { name: 'Notifications' }));
    expect(await screen.findByText(/could not be loaded/i)).toBeInTheDocument();
    expect(apiPost).not.toHaveBeenCalled();
  });

  it('timeAgo reads server times as UTC', () => {
    const now = Date.parse('2026-12-18T12:00:00Z');
    expect(timeAgo('2026-12-18 11:55:00', now)).toBe('5 min ago');
    expect(timeAgo('2026-12-18T09:00:00Z', now)).toBe('3 h ago');
    expect(timeAgo('2026-12-16T12:00:00Z', now)).toBe('2 days ago');
  });
});
