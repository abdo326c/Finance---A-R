import type { ReactElement } from 'react';
import { render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { vi } from 'vitest';
import { EMPTY_LOOKUPS, LookupsContext, type SystemLookups } from '../context/useLookups';
import { ToastContext, type ToastContextValue } from '../context/useToast';

/** Render a page with the router, lookups and toast providers it expects. */
export function renderWithProviders(ui: ReactElement, opts: { route?: string; lookups?: Partial<SystemLookups> } = {}) {
  const toast: ToastContextValue = {
    toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
    confirm: vi.fn(async () => true),
  };
  // A fixed period, so tests don't depend on today's date (the app's fallback follows the calendar).
  const lookups = {
    ...EMPTY_LOOKUPS,
    years: [2026, 2025],
    active_academic_year: '2025/2026',
    active_term: 'Spring',
    active_tx_year: 2026,
    ...opts.lookups,
  };
  const result = render(
    <MemoryRouter initialEntries={[opts.route ?? '/']}>
      <LookupsContext.Provider value={{ lookups, loading: false, refreshLookups: vi.fn(async () => {}) }}>
        <ToastContext.Provider value={toast}>{ui}</ToastContext.Provider>
      </LookupsContext.Provider>
    </MemoryRouter>,
  );
  return { ...result, toast };
}
