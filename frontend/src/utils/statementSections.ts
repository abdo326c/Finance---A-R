export interface StatementRow {
  Debit: number;
  Credit: number;
  Currency: string;
}

export interface CurrencySection<T extends StatementRow> {
  currency: string;
  /** The rows in this currency, in the server's date order, each with its running balance. */
  rows: { t: T; balance: number }[];
  debit: number;
  credit: number;
}

/**
 * Splits statement rows by currency (EGP first, then the order the server's totals
 * use), keeping the date order inside each currency. The running balance (debits
 * less credits) is kept per currency: amounts in two currencies are never added.
 */
export function splitByCurrency<T extends StatementRow>(transactions: T[], order: string[] = []): CurrencySection<T>[] {
  const byCurrency = new Map<string, CurrencySection<T>>();
  for (const t of transactions) {
    const currency = (t.Currency || 'EGP').toUpperCase();
    let section = byCurrency.get(currency);
    if (!section) {
      section = { currency, rows: [], debit: 0, credit: 0 };
      byCurrency.set(currency, section);
    }
    section.debit += Number(t.Debit) || 0;
    section.credit += Number(t.Credit) || 0;
    section.rows.push({ t, balance: section.debit - section.credit });
  }
  const rank = (c: string) => {
    if (c === 'EGP') return -1;
    const i = order.indexOf(c);
    return i >= 0 ? i : order.length;
  };
  return [...byCurrency.values()].sort((a, b) => rank(a.currency) - rank(b.currency) || a.currency.localeCompare(b.currency));
}
