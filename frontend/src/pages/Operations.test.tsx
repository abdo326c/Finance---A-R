import { act, fireEvent, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Operations from './Operations';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({
  api: { get: vi.fn(), post: vi.fn() },
  BULK_TIMEOUT_MS: 1000,
}));
vi.mock('../utils/auth', () => ({ isEditorOrAdmin: () => true }));

const { api } = await import('../utils/api');
const apiGet = vi.mocked(api.get);
const apiPost = vi.mocked(api.post);

const SID = '261000123';

/** The <input>/<select> that follows a label with this exact text. */
function field(label: string): HTMLInputElement {
  const el = screen.getByText(label, { selector: 'label' }).parentElement!.querySelector('input, select');
  if (!el) throw new Error(`no field for ${label}`);
  return el as HTMLInputElement;
}

function change(label: string, value: string) {
  fireEvent.change(field(label), { target: { value } });
}

async function submit() {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /Process Transaction/ }));
  });
}

const postedPayloads = () =>
  apiPost.mock.calls.filter(([url]) => url === '/api/operations/transaction').map(([, body]) => body as Record<string, unknown>);

async function setup(action?: string) {
  renderWithProviders(<Operations />, { route: `/operations?sid=${SID}` });
  if (action) change('Action Type', action);
  change('Date', '2026-03-01');
  await act(async () => {});
}

describe('Operations posting form', () => {
  beforeEach(() => {
    apiGet.mockResolvedValue({ data: [] });
    apiPost.mockResolvedValue({ data: { message: 'Posted PAY-000001 for Test Student!' } });
  });

  it('sends a payment with the exact amount, bank details and currency', async () => {
    await setup();
    change('Bank Name', 'CIB');
    change('Bank Ref No', 'REF-77');
    change('Amount Paid (EGP)', '2500.5');
    change('Internal Note (Optional)', 'note');
    await submit();

    expect(postedPayloads()).toEqual([{
      action_type: 'Payment Receipt',
      student_id: Number(SID),
      date: '2026-03-01',
      term: 'Spring',
      year: 2026,
      bypass_dup: false,
      bank_name: 'CIB',
      bank_ref: 'REF-77',
      amount_paid: 2500.5,
      reg_hours: 0,
      description: '',
      hours_delta: 0,
      fee_amount: 0,
      debit: 0,
      credit: 0,
      internal_note: 'note',
      currency: 'EGP',
    }]);
    expect(screen.getByText('Posted PAY-000001 for Test Student!')).toBeInTheDocument();
    // The amount is cleared so the same payment isn't posted twice by accident.
    expect(field('Amount Paid (EGP)').value).toBe('');
  });

  it('sends an Other Fees charge in USD', async () => {
    await setup('Other Fees');
    change('Currency', 'USD');
    change('Fee Amount (USD)', '120.75');
    change('Description', 'Bus');
    await submit();

    expect(postedPayloads()).toHaveLength(1);
    expect(postedPayloads()[0]).toMatchObject({
      action_type: 'Other Fees', fee_amount: 120.75, amount_paid: 0, description: 'Bus', currency: 'USD',
    });
  });

  it('sends a general adjustment with both sides', async () => {
    await setup('General Adjustment');
    change('Debit (EGP)', '100');
    change('Credit (EGP)', '400');
    change('Description', 'Fix');
    await submit();

    expect(postedPayloads()[0]).toMatchObject({ action_type: 'General Adjustment', debit: 100, credit: 400, currency: 'EGP' });
  });

  it('sends an invoice by hours and leaves the currency to the server', async () => {
    await setup('Invoice');
    change('Registered Credit Hours', '12');
    await submit();

    const body = postedPayloads()[0];
    expect(body).toMatchObject({ action_type: 'Invoice', reg_hours: 12, description: 'Tuition Invoice' });
    expect(body.currency).toBeUndefined();
  });

  it('blocks a non-numeric student ID without calling the API', async () => {
    renderWithProviders(<Operations />, { route: '/operations?sid=abc' });
    change('Amount Paid (EGP)', '100');
    await submit();

    expect(postedPayloads()).toHaveLength(0);
    expect(screen.getByText('Please enter a valid Student ID.')).toBeInTheDocument();
  });

  it('blocks a negative payment amount', async () => {
    await setup();
    change('Amount Paid (EGP)', '-500');
    await submit();
    expect(postedPayloads()).toHaveLength(0);
  });

  it('blocks a missing payment amount', async () => {
    await setup();
    await submit();
    expect(postedPayloads()).toHaveLength(0);
  });

  it('shows the server error when the posting is refused', async () => {
    apiPost.mockRejectedValueOnce(new Error('Duplicate: a Payment Receipt of 500.00 EGP was already posted today'));
    await setup();
    change('Amount Paid (EGP)', '500');
    await submit();
    expect(screen.getByText(/Duplicate: a Payment Receipt of 500.00 EGP/)).toBeInTheDocument();
    expect(field('Amount Paid (EGP)').value).toBe('500');
  });

  it('blocks a zero payment amount', async () => {
    await setup();
    change('Amount Paid (EGP)', '0');
    await submit();
    expect(postedPayloads()).toHaveLength(0);
  });

  it('uploads an invoice supporting document with the posted reference_no', async () => {
    apiPost
      .mockResolvedValueOnce({ data: { message: 'Posted INV-000123 for Test Student!', reference_no: 'INV-000123' } })
      .mockResolvedValueOnce({ data: { id: 10, size_bytes: 120 } });

    await setup('Invoice');
    change('Registered Credit Hours', '6');

    const fileInput = document.getElementById('ops-attachment-file') as HTMLInputElement;
    const pdfFile = new File(['%PDF-1.4\n%%EOF\n'], 'invoice_memo.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });

    await submit();

    expect(postedPayloads()).toHaveLength(1);
    const attCall = apiPost.mock.calls.find(([url]) => url === `/api/attachments/student/${SID}`);
    expect(attCall).toBeDefined();
    const form = attCall![1] as FormData;
    expect(form.get('category')).toBe('Invoice');
    expect(form.get('reference_no')).toBe('INV-000123');
    expect(form.get('file')).toBe(pdfFile);
  });
});
