import { createContext, useContext } from 'react';

export interface SystemLookups {
  years: number[];
  colleges: string[];
  terms: string[];
  statuses: string[];
  scholarships: Record<string, number>;
}

export interface LookupsContextValue {
  lookups: SystemLookups;
  loading: boolean;
  refreshLookups: () => Promise<void>;
}

export const EMPTY_LOOKUPS: SystemLookups = {
  years: [],
  colleges: [],
  terms: ['Fall', 'Spring', 'Summer'],
  statuses: ['Active', 'Inactive', 'Graduated', 'Program Withdraw', 'Semester Withdraw'],
  scholarships: {},
};

export const LookupsContext = createContext<LookupsContextValue | undefined>(undefined);

export function useLookups(): LookupsContextValue {
  const ctx = useContext(LookupsContext);
  if (!ctx) {
    throw new Error('useLookups must be used within a LookupsProvider');
  }
  return ctx;
}
