import { fireEvent, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import FawryDailyCheck, { type FawryDailyCheckResult, type LastDailyCheckRun } from './FawryDailyCheck';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({ api: { get: vi.fn() } }));

const { api } = await import('../utils/api');
const apiGet = vi.mocked(api.get);

const base: FawryDailyCheckResult = {
  ok: true, mapping: 'Tuition', start_date: '2026-11-08', end_date: '2026-12-07', grace_days: 3,
  fawry_count: 40, fawry_amount: 400000, unposted_count: 0, unposted_amount: 0, unposted_days: [],
  no_student_id_count: 0, vanished_count: 0, links_checked: 120,
};

let lastRuns: { scheduled: LastDailyCheckRun | null; manual: LastDailyCheckRun | null } = { scheduled: null, manual: null };

/** The card asks for the stored last runs on mount and the live check on click. */
function mockCheck(res: { data: unknown }) {
  apiGet.mockImplementation(async (url: string) => (
    url === '/api/reconciliation/daily-check/last' ? { data: lastRuns } : res
  ) as never);
}

describe('FawryDailyCheck', () => {
  beforeEach(() => {
    lastRuns = { scheduled: null, manual: null };
  });

  it('shows the last automatic run before anyone clicks', async () => {
    lastRuns = {
      scheduled: {
        run_at: '2026-12-18T05:00:00+00:00', source: 'scheduled', ok: false,
        unposted_count: 4, unposted_amount: 2000, unposted_day_count: 2, bm_unposted_count: 1, vanished_count: 0,
      },
      manual: null,
    };
    mockCheck({ data: base });
    renderWithProviders(<FawryDailyCheck />);
    expect(await screen.findByText(/last automatic check/i)).toBeInTheDocument();
    expect(screen.getByText(/4 fawry and 1 bm payment\(s\) not posted/i)).toBeInTheDocument();
  });

  it('says when the automatic check could not run', async () => {
    lastRuns = { scheduled: { run_at: '2026-12-18T05:00:00+00:00', source: 'scheduled', ok: false, error: 'unavailable' }, manual: null };
    mockCheck({ data: base });
    renderWithProviders(<FawryDailyCheck />);
    expect(await screen.findByText(/could not run/i)).toBeInTheDocument();
  });

  it('says all is posted when Fawry and A/R agree', async () => {
    mockCheck({ data: base });
    renderWithProviders(<FawryDailyCheck />);
    fireEvent.click(screen.getByRole('button', { name: /check now/i }));

    expect(await screen.findByText(/all are posted in a\/r/i)).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/api/reconciliation/daily-check', { params: { days: 30 } });
  });

  it('lists the days with unposted payments and asks for the chosen window', async () => {
    mockCheck({
      data: {
        ...base, ok: false, unposted_count: 3, unposted_amount: 1500, vanished_count: 2,
        unposted_days: [
          { date: '2026-11-20', fawry_count: 5, fawry_amount: 5000, posted_count: 3, posted_amount: 4000, unposted_count: 2, unposted_amount: 1000 },
          { date: '2026-11-21', fawry_count: 1, fawry_amount: 500, posted_count: 0, posted_amount: 0, unposted_count: 1, unposted_amount: 500 },
        ],
      },
    });
    renderWithProviders(<FawryDailyCheck />);
    fireEvent.change(screen.getByLabelText('Days to check'), { target: { value: '7' } });
    fireEvent.click(screen.getByRole('button', { name: /check now/i }));

    const table = await screen.findByRole('table');
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows.map(r => within(r).getAllByRole('cell')[0].textContent)).toEqual(['2026-11-20', '2026-11-21']);
    expect(screen.getByText(/3 not posted in a\/r/i)).toBeInTheDocument();
    expect(screen.getByText(/2 linked payment\(s\) are no longer valid/i)).toBeInTheDocument();
    expect(apiGet).toHaveBeenLastCalledWith('/api/reconciliation/daily-check', { params: { days: 7 } });
  });

  it('reports BM deposits not posted, and unmatched ones separately', async () => {
    mockCheck({
      data: {
        ...base, ok: false,
        bm: {
          currency: 'USD', deposit_count: 4, deposit_amount: 6000, unposted_count: 1, unposted_amount: 1500,
          unmatched_count: 2, unmatched_amount: 900,
          unposted_days: [{ date: '2026-11-25', deposit_count: 2, deposit_amount: 3000, posted_count: 1, posted_amount: 1500, unposted_count: 1, unposted_amount: 1500 }],
        },
      },
    });
    renderWithProviders(<FawryDailyCheck />);
    fireEvent.click(screen.getByRole('button', { name: /check now/i }));

    expect(await screen.findByText(/BM deposits: 4 matched to a student/)).toBeInTheDocument();
    expect(screen.getByText(/1 not posted in A\/R \(1,500.00 USD\)/)).toBeInTheDocument();
    expect(screen.getByText(/2 deposit\(s\) \(900.00 USD\) are not matched/)).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'BM deposits not posted' });
    expect(within(table).getByText('2026-11-25')).toBeInTheDocument();
  });
});
