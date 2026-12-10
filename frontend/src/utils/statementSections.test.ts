import { describe, expect, it } from 'vitest';
import { splitByCurrency } from './statementSections';

const row = (ref: string, Currency: string, Debit: number, Credit: number) => ({ ref, Currency, Debit, Credit });

describe('splitByCurrency', () => {
  it('keeps each currency together with its own running balance', () => {
    const rows = [
      row('FEE-1', 'EGP', 1500, 0),
      row('PAY-1', 'EGP', 0, 1500),
      row('INV-1', 'USD', 800, 0),
      row('PAY-2', 'USD', 0, 800),
      row('INV-2', 'USD', 1410, 0),
      row('FEE-2', 'EGP', 100, 0),
    ];
    const sections = splitByCurrency(rows, ['USD', 'EGP']);

    expect(sections.map(s => s.currency)).toEqual(['EGP', 'USD']);
    const [egp, usd] = sections;
    expect(egp.rows.map(r => [r.t.ref, r.balance])).toEqual([['FEE-1', 1500], ['PAY-1', 0], ['FEE-2', 100]]);
    expect([egp.debit, egp.credit]).toEqual([1600, 1500]);
    expect(usd.rows.map(r => [r.t.ref, r.balance])).toEqual([['INV-1', 800], ['PAY-2', 0], ['INV-2', 1410]]);
    expect([usd.debit, usd.credit]).toEqual([2210, 800]);
  });

  it('gives one section when there is one currency, and treats a blank currency as EGP', () => {
    const sections = splitByCurrency([row('A', '', 10, 0), row('B', 'egp', 0, 4)]);
    expect(sections).toHaveLength(1);
    expect(sections[0].currency).toBe('EGP');
    expect(sections[0].rows.map(r => r.balance)).toEqual([10, 6]);
  });
});
