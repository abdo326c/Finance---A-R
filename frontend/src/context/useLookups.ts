import { createContext, useContext } from 'react';
import { currentAcademicYear, currentTerm, currentTxYear } from '../utils/academicYear';

export interface SystemLookups {
  years: number[];
  colleges: string[];
  levels: string[];
  terms: string[];
  statuses: string[];
  scholarships: Record<string, number>;
  active_academic_year: string;
  active_term: string;
  active_tx_year: number;
  usd_to_egp: number;
}

export interface LookupsContextValue {
  lookups: SystemLookups;
  loading: boolean;
  refreshLookups: () => Promise<void>;
}

export const EMPTY_LOOKUPS: SystemLookups = {
  years: [],
  colleges: [],
  levels: ['UG', 'PG'],
  terms: ['Fall', 'Spring', 'Summer'],
  statuses: ['Active', 'Inactive', 'Graduated', 'Program Withdraw', 'Semester Withdraw'],
  scholarships: {},
  active_academic_year: currentAcademicYear(),
  active_term: currentTerm(),
  active_tx_year: currentTxYear(),
  usd_to_egp: 50,
};

export const LookupsContext = createContext<LookupsContextValue | undefined>(undefined);

export function useLookups(): LookupsContextValue {
  const ctx = useContext(LookupsContext);
  if (!ctx) {
    throw new Error('useLookups must be used within a LookupsProvider');
  }
  return ctx;
}
