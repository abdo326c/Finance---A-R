import { act, fireEvent, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import StudentStatement from './StudentStatement';
import { renderWithProviders } from '../test/renderWithProviders';

vi.mock('../utils/api', () => ({
  api: { get: vi.fn(), post: vi.fn() },
  BULK_TIMEOUT_MS: 1000,
}));

const { api } = await import('../utils/api');
const apiGet = vi.mocked(api.get);

type Params = { params?: Record<string, string>; signal?: AbortSignal };

function statementResponse(sid: string) {
  return {
    data: {
      transactions: [{
        Date: '2026-02-01', 'Ref No': `INV-${sid}`, Term: 'Spring', Year: 2026, Type: 'Invoice',
        Description: `Tuition for ${sid}`, Debit: 1000, Credit: 0, Currency: 'EGP', 'Student ID': Number(sid),
      }],
      currency_totals: [],
    },
  };
}

const searchCalls = () => apiGet.mock.calls.filter(([url]) => url === '/api/statement/search');

async function typeStudent(value: string) {
  fireEvent.change(screen.getByPlaceholderText('Search student ID or name...'), { target: { value } });
  await act(async () => { vi.advanceTimersByTime(450); });
}

describe('StudentStatement search', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // Name suggestions (autocomplete) answer with nothing.
    apiGet.mockImplementation(async (url: string) => (url === '/api/statement/search' ? statementResponse('0') : { data: [] }));
  });

  it('waits for a full student ID before searching', async () => {
    renderWithProviders(<StudentStatement />, { route: '/statement' });

    await typeStudent('2610');
    await typeStudent('Ahmed');
    expect(searchCalls()).toHaveLength(0);

    await typeStudent('261002200');
    expect(searchCalls()).toHaveLength(1);
    expect((searchCalls()[0][1] as Params).params).toEqual({ sid: '261002200' });
  });

  it('cancels an older search so its late answer never replaces the newer one', async () => {
    const pending: Array<{ sid: string; signal: AbortSignal; resolve: (v: unknown) => void }> = [];
    apiGet.mockImplementation((url, config) => {
      if (url !== '/api/statement/search') return Promise.resolve({ data: [] });
      const { params, signal } = config as Params;
      return new Promise(resolve => {
        pending.push({ sid: params!.sid, signal: signal!, resolve });
      });
    });
    renderWithProviders(<StudentStatement />, { route: '/statement' });

    await typeStudent('261000001');
    await typeStudent('261000002');
    expect(pending.map(p => p.sid)).toEqual(['261000001', '261000002']);
    expect(pending[0].signal.aborted).toBe(true);
    expect(pending[1].signal.aborted).toBe(false);

    // Newer answer first, then the stale one arrives late.
    await act(async () => { pending[1].resolve(statementResponse('261000002')); });
    await act(async () => { pending[0].resolve(statementResponse('261000001')); });

    expect(screen.getByText('Tuition for 261000002')).toBeInTheDocument();
    expect(screen.queryByText('Tuition for 261000001')).not.toBeInTheDocument();
  });

  it('displays the student glimpse bar with name, college, and email', async () => {
    apiGet.mockImplementation(async (url: string) => (
      url === '/api/statement/search'
        ? {
            data: {
              ...statementResponse('261002969').data,
              student: {
                id: 261002969,
                name: 'Ian Muriithi Mwenda',
                college: 'MOT',
                level: 'PG',
                program: 'Management of Technology',
                email: 'i.muriithi@nu.edu.eg',
                mobile: null,
                nationality: 'Kenyan',
                is_sponsored: false,
                sponsor_name: null,
                is_held: false,
              },
            },
          }
        : { data: [] }
    ));

    renderWithProviders(<StudentStatement />, { route: '/statement' });
    await typeStudent('261002969');

    expect(screen.getByText('Ian Muriithi Mwenda')).toBeInTheDocument();
    expect(screen.getByText(/MOT \(PG\) · Management of Technology/)).toBeInTheDocument();
    expect(screen.getByText('i.muriithi@nu.edu.eg')).toBeInTheDocument();
  });
});
