import { act, fireEvent, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import FawryLiveSync from './FawryLiveSync';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  BULK_TIMEOUT_MS: 1000,
}));
vi.mock('../utils/auth', () => ({ isAccountantOrAdmin: () => true }));

const { api } = await import('../utils/api');
const apiGet = vi.mocked(api.get);
const apiPost = vi.mocked(api.post);

const payment = (ref: string, amount: number, extra: Record<string, unknown> = {}) => ({
  reference_number: ref, student_id: 261000001, student_name: 'Test Student', college: 'ENG',
  payment_date: '2026-11-20', amount, bank: 'CIB', item_name: 'Tuition', mapping: 'Tuition',
  is_settled: true, erp_batch_number: null, ...extra,
});

function previewWith(pending: unknown[]) {
  apiPost.mockResolvedValue({
    data: { connected: true, pending, already_synced_count: 0, total_pending_amount: 0, migrated_count: 0 },
  });
}

const previewCalls = () => apiPost.mock.calls.filter(([url]) => url === '/api/fawry-sync/preview');

async function flush(ms = 0) {
  await act(async () => { vi.advanceTimersByTime(ms); });
}

describe('FawryLiveSync', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    apiGet.mockResolvedValue({ data: { connected: true, closed_periods: [], student_master_count: 10 } });
  });

  it('shows exactly one table row per pending payment, in order', async () => {
    previewWith([
      payment('REF-1', 1000),
      payment('REF-2', 46040, {
        item_name: 'Tuition + SU Fees', mapping: 'Tuition + Other Fees',
        items: [
          { item_name: 'Tuition', mapping: 'Tuition', amount: 45540 },
          { item_name: 'SU Fees', mapping: 'Other Fees', amount: 500 },
        ],
      }),
      payment('REF-3', 250),
    ]);
    renderWithProviders(<FawryLiveSync />);
    await flush();

    const rows = screen.getAllByRole('checkbox', { name: /^Select REF-/ }).map(cb => cb.closest('tr')!);
    expect(rows.map(r => within(r).getAllByRole('cell')[1].textContent)).toEqual(['REF-1', 'REF-2', 'REF-3']);
    expect(within(rows[1]).getByText('2 items')).toBeInTheDocument();
    expect(within(rows[1]).getByText('46,040.00')).toBeInTheDocument();

    // A narrower result replaces the table instead of adding to it.
    previewWith([payment('REF-3', 250)]);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Refresh Preview/ })); });
    await flush();
    expect(screen.getAllByRole('checkbox', { name: /^Select REF-/ })).toHaveLength(1);
  });

  it('reloads once after the date stops changing, not on every keystroke', async () => {
    previewWith([]);
    const { container } = renderWithProviders(<FawryLiveSync />);
    await flush();
    expect(previewCalls()).toHaveLength(1);

    const from = container.querySelector('input[type="date"]') as HTMLInputElement;
    for (const value of ['0002-11-01', '0020-11-01', '0202-11-01', '2026-11-01']) {
      fireEvent.change(from, { target: { value } });
      await flush(100);
    }
    expect(previewCalls()).toHaveLength(1);

    await flush(500);
    await flush(); // the reload itself starts on the next tick
    expect(previewCalls()).toHaveLength(2);
    expect(previewCalls()[1][1]).toMatchObject({ start_date: '2026-11-01' });
  });

  it('lists BM deposits in USD, blocks unmatched ones and posts only matched ones', async () => {
    previewWith([]);
    renderWithProviders(<FawryLiveSync />);
    await flush();

    apiPost.mockImplementation(async (url: string) => (url === '/api/fawry-sync/preview'
      ? {
        data: {
          connected: true, source: 'bm', currency: 'USD', already_synced_count: 0, migrated_count: 0,
          total_pending_amount: 1500, unmatched_student_count: 1,
          pending: [
            payment('BM-1', 1500, { bank: 'Banque Misr', item_name: 'Cash Deposit', currency: 'USD', postable: true }),
            payment('BM-2', 900, {
              student_id: null, bank: 'Banque Misr', item_name: 'Cash Deposit', currency: 'USD',
              postable: false, block_reason: 'No student ID',
            }),
          ],
        },
      }
      : { data: { posted_count: 1, skipped_count: 0, batch_id: 'BM-SYNC-X', total_amount: 1500, totals_by_currency: { USD: 1500 } } }));
    await act(async () => {
      fireEvent.change(screen.getByDisplayValue('Fawry payments'), { target: { value: 'bm' } });
    });
    await flush();

    expect(previewCalls().at(-1)![1]).toMatchObject({ source: 'bm' });
    expect(screen.getByText('Amount (USD)', { selector: 'th' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Select BM-2' })).toBeDisabled();
    expect(screen.getByText('No student ID')).toBeInTheDocument();
    expect(screen.getByText('1 Not Matched to a Student')).toBeInTheDocument();

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Post 1 Payment\(s\) \(1,500 USD\)/ })); });
    const post = apiPost.mock.calls.find(([url]) => url === '/api/fawry-sync/post');
    expect(post![1]).toMatchObject({ source: 'bm', allocation_mode: 'auto', reference_numbers: ['BM-1'] });
  });

  it('displays bank-based split allocation slices and updates active banks config', async () => {
    apiPost.mockResolvedValue({
      data: {
        connected: true,
        already_synced_count: 0,
        total_pending_amount: 6000,
        migrated_count: 0,
        active_term_banks: ['ADIB64'],
        pending: [
          payment('REF-SPLIT', 6000, {
            bank: 'NUADCB136',
            allocation_rule: 'oldest_first',
            allocations: [
              { term: 'Fall', academic_year: 2025, amount: 4000 },
              { term: 'Spring', academic_year: 2026, amount: 2000 },
            ],
          }),
        ],
      },
    });
    renderWithProviders(<FawryLiveSync />);
    await flush();

    expect(screen.getByText('Fall 2025: 4,000')).toBeInTheDocument();
    expect(screen.getByText('Spring 2026: 2,000')).toBeInTheDocument();
    expect(screen.getByText('Oldest First')).toBeInTheDocument();
  });
});
