import { act, fireEvent, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import BulkOperations from './BulkOperations';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({
  api: { get: vi.fn(), post: vi.fn() },
  BULK_TIMEOUT_MS: 1000,
}));
vi.mock('../utils/auth', () => ({ isAccountantOrAdmin: () => true }));

const { api } = await import('../utils/api');
const apiGet = vi.mocked(api.get);
const apiPost = vi.mocked(api.post);

const pcRow = (n: number, extra: Record<string, unknown>) => ({
  csv_row_index: n, student_id: 261000001, student_name: 'Test Student',
  pc_charge_credit_number: `CC-${n}`, pc_receipt_number: `RC-${n}`, entry_date: '2026-02-10',
  term: 'Spring', academic_year: 2026, raw_desc: 'x', charge_code: 'x', hours_change: 0,
  scholarship_type_id: null, scholarship_percentage: null, ...extra,
});

const VALID_ROWS = [
  pcRow(0, { summary_type: 'TUIT', charge_credit_type: 'C', amount: 5000, computed_desc: 'Tuition: 5.0 CH @ 1000', hours_change: 5, transaction_type: 'Invoice' }),
  pcRow(1, { summary_type: 'BANK', charge_credit_type: 'R', amount: 2000, computed_desc: 'Bank: CIB | Ref: 1', transaction_type: 'Payment Receipt' }),
  pcRow(2, { summary_type: 'FEES', charge_credit_type: 'C', amount: 300.5, computed_desc: 'Lab fee', transaction_type: 'Invoice' }),
];

const PREVIEW = {
  valid_rows: VALID_ROWS,
  skipped_rows: [{ PEOPLE_ORG_ID: '999', SUMMARY_TYPE: 'FEES', AMOUNT: '777', 'Error Reason': 'Student ID 999 not found in database' }],
  summary_counts: { TUIT: { count: 1, amount: 5000 }, BANK: { count: 1, amount: 2000 }, FEES: { count: 2, amount: 1077.5 } },
};

const callsTo = (url: string) => apiPost.mock.calls.filter(([u]) => u === url);

function kpi(label: string): string {
  return screen.getByText(label).parentElement!.querySelector('.kpi-value')!.textContent ?? '';
}

async function openPowerCampusAndPreview() {
  const view = renderWithProviders(<BulkOperations />);
  fireEvent.click(screen.getByRole('button', { name: /Power Campus Sync/ }));
  const input = view.container.querySelector('#pc-file') as HTMLInputElement;
  const file = new File(['PEOPLE_ORG_ID,AMOUNT\n261000001,5000\n'], 'pc.csv', { type: 'text/csv' });
  await act(async () => { fireEvent.change(input, { target: { files: [file] } }); });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Generate Audit Preview/ })); });
  return { ...view, file };
}

describe('BulkOperations - Power Campus preview and commit', () => {
  beforeEach(() => {
    apiGet.mockResolvedValue({ data: {} });
    apiPost.mockImplementation(async (url: string) => {
      if (url === '/api/bulk/power-campus/preview') return { data: PREVIEW };
      if (url === '/api/bulk/power-campus/commit') return { data: { message: 'Success', batch_id: 'PC-BULK-1', imported_count: 3 } };
      throw new Error(`unexpected POST ${url}`);
    });
  });

  it('previews without committing and shows the preview totals', async () => {
    const { file } = await openPowerCampusAndPreview();

    const [previewCall] = callsTo('/api/bulk/power-campus/preview');
    const form = previewCall[1] as FormData;
    expect(form.get('file')).toBe(file);
    expect(JSON.parse(form.get('filters') as string)).toEqual({
      startDate: '', endDate: '', term: '', year: '', chargeType: '', summaryType: '', chargeCode: '',
    });
    expect(callsTo('/api/bulk/power-campus/commit')).toHaveLength(0);

    expect(kpi('Valid Rows')).toBe('3');
    expect(kpi('Skipped / Errors')).toBe('1');
    expect(kpi('Total Evaluated')).toBe('4');
    expect(screen.getByText(/^TUIT: 1 \(EGP\s5,000\.00\)$/)).toBeInTheDocument();
    expect(screen.getByText(/^BANK: 1 \(EGP\s2,000\.00\)$/)).toBeInTheDocument();
    expect(screen.getByText(/^FEES: 2 \(EGP\s1,077\.50\)$/)).toBeInTheDocument();
    expect(screen.getByText('Student ID 999 not found in database')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Confirm & Post 3 Transactions/ })).toBeEnabled();
  });

  it('commits exactly the previewed rows after confirmation', async () => {
    const { toast } = await openPowerCampusAndPreview();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Confirm & Post 3 Transactions/ })); });

    expect(toast.confirm).toHaveBeenCalledWith(expect.objectContaining({
      message: 'Are you sure you want to post 3 transactions to the database?',
    }));
    const commits = callsTo('/api/bulk/power-campus/commit');
    expect(commits).toHaveLength(1);
    expect(commits[0][1]).toEqual({ rows: VALID_ROWS });
    const amounts = (commits[0][1] as { rows: Array<{ amount: number }> }).rows.map(r => r.amount);
    expect(amounts).toEqual([5000, 2000, 300.5]);

    expect(screen.getByText('Batch Successfully Posted')).toBeInTheDocument();
    expect(screen.getByText('Imported 3 transactions.')).toBeInTheDocument();
    expect(screen.getByText('Batch ID: PC-BULK-1')).toBeInTheDocument();
    // The preview is gone, so the same batch can't be posted again from this screen.
    expect(screen.queryByRole('button', { name: /Confirm & Post/ })).not.toBeInTheDocument();
  });

  it('does not commit when the confirmation is cancelled', async () => {
    const { toast } = await openPowerCampusAndPreview();
    vi.mocked(toast.confirm).mockResolvedValueOnce(false);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Confirm & Post 3 Transactions/ })); });

    expect(callsTo('/api/bulk/power-campus/commit')).toHaveLength(0);
    expect(screen.getByRole('button', { name: /Confirm & Post 3 Transactions/ })).toBeInTheDocument();
  });

  it('cannot commit a preview with no valid rows', async () => {
    apiPost.mockImplementation(async () => ({ data: { valid_rows: [], skipped_rows: PREVIEW.skipped_rows, summary_counts: {} } }));
    await openPowerCampusAndPreview();
    expect(screen.getByRole('button', { name: /Confirm & Post 0 Transactions/ })).toBeDisabled();
  });
});

describe('BulkOperations - standard upload', () => {
  it('sends the chosen batch type and file, then shows the batch result', async () => {
    apiPost.mockResolvedValue({
      data: {
        batch_id: 'BULK-PAY-1', success_count: 5, failed_count: 1,
        failed_rows: [{ ID: 261000999, 'Error Reason': 'Unsupported currency', Amount: 10 }],
      },
    });
    const { container, toast } = renderWithProviders(<BulkOperations />);
    fireEvent.click(screen.getByLabelText('Bulk Other Fees'));
    const file = new File(['x'], 'fees.xlsx');
    fireEvent.change(container.querySelector('#bulk-file') as HTMLInputElement, { target: { files: [file] } });
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Confirm & Run Batch/ })); });

    expect(apiPost).toHaveBeenCalledTimes(1);
    const [url, body] = apiPost.mock.calls[0];
    expect(url).toBe('/api/bulk/upload');
    const form = body as FormData;
    expect(form.get('b_type')).toBe('Bulk Other Fees');
    expect(form.get('use_active_period')).toBe('true');
    expect(form.get('file')).toBe(file);

    expect(screen.getByText('Batch Results (ID: BULK-PAY-1)')).toBeInTheDocument();
    expect(kpi('Successfully Processed')).toBe('5');
    expect(kpi('Failed / Skipped')).toBe('1');
    const failedRow = screen.getByText('Unsupported currency').closest('tr')!;
    expect(within(failedRow).getByText('261000999')).toBeInTheDocument();
    expect(toast.toast.warning).toHaveBeenCalledWith('Batch completed: 5 succeeded, 1 failed.');
  });
});
