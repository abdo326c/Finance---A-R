import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Dashboard, { type DashboardData } from './Dashboard';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({
  cachedGet: vi.fn(),
  api: { get: vi.fn(), post: vi.fn() },
  BULK_TIMEOUT_MS: 1000,
}));

const { cachedGet } = await import('../utils/api');
const cachedGetMock = vi.mocked(cachedGet);

const SAMPLE_DASHBOARD: DashboardData = {
  metrics: {
    gross_billed: 1_200_000,
    total_discounts: 200_000,
    total_payments: 750_000,
    net_balance: 250_000,
    net_adjustments: 0,
    total_students: 40,
    ug_count: 30,
    pg_count: 10,
    active_count: 35,
  },
  usd_to_egp: 50,
  currency_summary: [
    {
      currency: 'EGP',
      students: 35,
      gross_billed: 950_000,
      discounts: 150_000,
      net_expected: 800_000,
      payments: 600_000,
      net_balance: 200_000,
      collection_rate: 75,
      students_owing: 12,
      total_owing: 210_000,
      students_credit: 2,
      total_credit: 10_000,
    },
    {
      currency: 'USD',
      students: 5,
      gross_billed: 5_000,
      discounts: 1_000,
      net_expected: 4_000,
      payments: 3_000,
      net_balance: 1_000,
      collection_rate: 75,
      students_owing: 2,
      total_owing: 1_000,
      students_credit: 0,
      total_credit: 0,
    },
  ],
  account_standing: {
    settled: { count: 22, balance_egp: 0, billed_egp: 500_000, collected_egp: 500_000 },
    partial: { count: 10, balance_egp: 150_000, billed_egp: 350_000, collected_egp: 200_000 },
    unpaid: { count: 4, balance_egp: 110_000, billed_egp: 110_000, collected_egp: 0 },
    credit: { count: 2, balance_egp: -10_000, billed_egp: 40_000, collected_egp: 50_000 },
    no_activity: { count: 2, balance_egp: 0, billed_egp: 0, collected_egp: 0 },
  },
  balance_tiers: [
    { label: '< 10K', count: 5, balance_egp: 25_000 },
    { label: '10K – 50K', count: 6, balance_egp: 120_000 },
    { label: '50K – 150K', count: 3, balance_egp: 115_000 },
    { label: '150K+', count: 0, balance_egp: 0 },
  ],
  top_debtors: [
    {
      student_id: 26100123,
      name: 'Mariam Hassan',
      college: 'ENG',
      level: 'UG',
      net_billed: 85_000,
      paid: 25_000,
      net_balance: 60_000,
      currency_balances: { EGP: 60_000 },
      is_sponsored: true,
      sponsor_name: 'Valeo',
      has_hold: true,
      is_disputed: false,
    },
  ],
  payment_channels: {
    fawry: { count: 18, amount_egp: 400_000 },
    bm: { count: 3, amount_egp: 150_000, amount_usd: 3_000 },
    ledger: { amount_egp: 200_000 },
  },
  scholarship_breakdown: [
    { name: 'Merit 50%', student_count: 14, amount_egp: 120_000, share_of_discounts_pct: 60, share_of_gross_pct: 10 },
  ],
  monthly_cashflow: [
    { month: '2026-10', net_billed: 600_000, collected: 450_000, payment_count: 15 },
    { month: '2026-11', net_billed: 400_000, collected: 300_000, payment_count: 6 },
  ],
  controls: {
    holds_count: 3,
    holds_balance: 95_000,
    disputes_count: 1,
    disputes_balance: 18_000,
  },
  sponsors_summary: {
    active_sponsors: 2,
    balances_by_currency: { EGP: 140_000 },
    top_sponsors: [{ id: 7, name: 'Valeo', sponsor_type: 'Corporate', balances: { EGP: 140_000 } }],
  },
  breakdown: [
    {
      College: 'ENG',
      Students: 25,
      Students_Owing: 9,
      UG_Count: 20,
      PG_Count: 5,
      Tuition_Billed: 800_000,
      Other_Fees: 50_000,
      Discounts: 150_000,
      Net_Receivable: 700_000,
      Payments: 550_000,
      Net_Balance: 150_000,
      Collection_Rate: 78.6,
      Discount_Rate: 17.6,
    },
    {
      College: 'CS',
      Students: 15,
      Students_Owing: 5,
      UG_Count: 10,
      PG_Count: 5,
      Tuition_Billed: 350_000,
      Other_Fees: 0,
      Discounts: 50_000,
      Net_Receivable: 300_000,
      Payments: 200_000,
      Net_Balance: 100_000,
      Collection_Rate: 66.7,
      Discount_Rate: 14.3,
    },
  ],
};

describe('Dashboard', () => {
  beforeEach(() => {
    localStorage.setItem('user_role', 'admin');
    cachedGetMock.mockReset();
    cachedGetMock.mockResolvedValue(SAMPLE_DASHBOARD);
  });

  it('omits header quick-action buttons and renders student accounts analytics', async () => {
    renderWithProviders(<Dashboard />, { route: '/dashboard' });

    expect(await screen.findByText('Native Currency Ledgers')).toBeInTheDocument();
    expect(cachedGetMock).toHaveBeenCalledWith(
      '/api/dashboard/metrics',
      expect.objectContaining({ params: { term: 'Spring', year: '2026', college: 'All Colleges', level: 'All Levels' } }),
      30_000,
    );
    expect(screen.getAllByText('Net Receivable').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByRole('link', { name: /post transaction/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /registration/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /bulk upload/i })).not.toBeInTheDocument();

    expect(screen.getByText('EGP Ledger')).toBeInTheDocument();
    expect(screen.getByText('USD Ledger')).toBeInTheDocument();
    expect(screen.getByText('Student Account Standing')).toBeInTheDocument();
    expect(screen.getByText('Collections by Channel')).toBeInTheDocument();
    expect(screen.getByText('Fawry Live Sync')).toBeInTheDocument();
    expect(screen.getByText('Banque Misr (USD)')).toBeInTheDocument();

    const debtorLink = screen.getByRole('link', { name: /26100123.*Mariam Hassan/i });
    expect(debtorLink).toHaveAttribute('href', '/statement?sid=26100123');
    expect(screen.getByText('Hold')).toBeInTheDocument();
    expect(screen.getByText('Merit 50%')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Valeo/i })).toHaveAttribute('href', '/sponsors?id=7');

    // Clicking a college row filters the dashboard by that college
    const collegeTable = screen.getByText('College Collection Performance').closest('.ledger-sheet')!;
    fireEvent.click(within(collegeTable as HTMLElement).getByText('ENG'));
    await waitFor(() => {
      expect(cachedGetMock).toHaveBeenLastCalledWith(
        '/api/dashboard/metrics',
        expect.objectContaining({ params: { term: 'Spring', year: '2026', college: 'ENG', level: 'All Levels' } }),
        30_000,
      );
    });
  });
});
