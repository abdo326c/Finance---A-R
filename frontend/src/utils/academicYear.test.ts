import { describe, expect, it } from 'vitest';
import { currentAcademicYear, currentTerm, currentTxYear } from './academicYear';

describe('academic period fallbacks', () => {
  it('starts the academic year in September', () => {
    expect(currentAcademicYear(new Date(2026, 7, 31))).toBe('2025/2026');
    expect(currentAcademicYear(new Date(2026, 8, 1))).toBe('2026/2027');
    expect(currentAcademicYear(new Date(2027, 2, 15))).toBe('2026/2027');
  });

  it('maps months to terms', () => {
    expect(currentTerm(new Date(2026, 11, 18))).toBe('Fall');
    expect(currentTerm(new Date(2027, 0, 10))).toBe('Fall');
    expect(currentTerm(new Date(2027, 2, 1))).toBe('Spring');
    expect(currentTerm(new Date(2027, 6, 1))).toBe('Summer');
  });

  it('uses the calendar year for transactions', () => {
    expect(currentTxYear(new Date(2026, 11, 18))).toBe(2026);
  });
});
