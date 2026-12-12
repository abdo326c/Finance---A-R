import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import axios from 'axios';
import { Link, useSearchParams } from 'react-router-dom';
import { ArrowUpRight, Search, Download, FileText, Mail, Phone, Globe, GraduationCap, ShieldAlert, Award, Paperclip } from 'lucide-react';
import './StudentStatement.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { switchToFawryApp } from '../utils/sso';
import { hasPaymentsAccess } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import StudentAutocomplete from '../components/StudentAutocomplete';
import PageHeader from '../components/PageHeader';
import { splitByCurrency } from '../utils/statementSections';

interface Transaction {
  "Student ID": number;
  "Name": string;
  "College": string;
  "Ref No": string;
  "Date": string;
  "Term": string;
  "Year": number;
  "Type": string;
  "Description": string;
  "Debit": number;
  "Credit": number;
  "Currency": string;
  "Payment Ref"?: string | null;
  "Payment Source"?: 'fawry' | 'bm' | null;
}

interface CurrencyTotals {
  currency: string;
  total_debit: number;
  total_credit: number;
  net_balance: number;
}

interface StudentGlimpse {
  id: number;
  name: string;
  college: string | null;
  level: string | null;
  program: string | null;
  email: string | null;
  mobile: string | null;
  nationality: string | null;
  is_sponsored: boolean;
  sponsor_name: string | null;
  is_held: boolean;
}

type BalanceTone = 'due' | 'credit' | 'settled';

// Auto-search only once the box holds a whole student ID (6+ digits). Partial IDs and
// names are left to the autocomplete; Enter still searches any numeric ID.
const isCompleteStudentId = (value: string) => /^\d{6,}$/.test(value.trim());

const balanceToneOf = (net: number): BalanceTone =>
  net > 0.01 ? 'due' : net < -0.01 ? 'credit' : 'settled';

export default function StudentStatement() {
  const [searchParams] = useSearchParams();
  const initialSid = searchParams.get('sid') || '';
  const { lookups } = useLookups();
  const { toast } = useToast();

  const [loading, setLoading] = useState(false);
  const [transactions, setTransactions] = useState<Transaction[]>([]);
  const [currencyTotals, setCurrencyTotals] = useState<CurrencyTotals[]>([]);
  const [student, setStudent] = useState<StudentGlimpse | null>(null);
  const [hasSearched, setHasSearched] = useState(false);

  // Form State
  const [sid, setSid] = useState(initialSid);
  const [sysRef, setSysRef] = useState('');
  const [bankRef, setBankRef] = useState('');
  const [term, setTerm] = useState('');
  const [year, setYear] = useState('');

  const buildParams = useCallback(() => {
    const params: Record<string, string> = {};
    if (/^\d+$/.test(sid.trim())) params.sid = sid.trim();
    if (sysRef) params.sys = sysRef;
    if (bankRef) params.bank = bankRef;
    if (term) params.terms = term;
    if (year) params.years = year;
    return params;
  }, [sid, sysRef, bankRef, term, year]);

  // Only the latest search may update the page; an older one still in flight is cancelled.
  const searchAbortRef = useRef<AbortController | null>(null);
  const hasSearchedRef = useRef(false);

  useEffect(() => () => searchAbortRef.current?.abort(), []);

  const executeSearch = useCallback(async () => {
    searchAbortRef.current?.abort();
    const controller = new AbortController();
    searchAbortRef.current = controller;
    setLoading(true);
    setHasSearched(true);
    hasSearchedRef.current = true;
    
    try {
      const response = await api.get('/api/statement/search', {
        params: buildParams(),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;

      setTransactions(response.data.transactions);
      setCurrencyTotals(response.data.currency_totals || []);
      setStudent(response.data.student || null);
    } catch (error: unknown) {
      if (axios.isCancel(error) || controller.signal.aborted) return;
      console.error("Error fetching statement", error);
      setTransactions([]);
      setStudent(null);
      toast.error(getApiErrorMessage(error, 'Failed to load statement transactions.'));
    } finally {
      if (searchAbortRef.current === controller) setLoading(false);
    }
  }, [buildParams, toast]);

  useEffect(() => {
    const delayDebounceFn = setTimeout(() => {
      if (isCompleteStudentId(sid) || sysRef.length >= 3 || bankRef.length >= 3) {
        void executeSearch();
      } else if (!sid && !sysRef && !bankRef && hasSearchedRef.current) {
        searchAbortRef.current?.abort();
        setLoading(false);
        setTransactions([]);
        setCurrencyTotals([]);
        setStudent(null);
      }
    }, 400);
    return () => clearTimeout(delayDebounceFn);
  }, [sid, sysRef, bankRef, term, year, executeSearch]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const numericSid = /^\d+$/.test(sid.trim());
    if (numericSid || sysRef || bankRef) {
      void executeSearch();
    }
  };

  const downloadFile = async (type: 'pdf' | 'excel') => {
    try {
      const response = await api.get(`/api/statement/${type}`, {
        params: buildParams(),
        responseType: 'blob'
      });
      
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Statement_${sid || 'Search'}.${type === 'excel' ? 'xlsx' : 'pdf'}`);
      document.body.appendChild(link);
      link.click();
      link.parentNode?.removeChild(link);
    } catch (error: unknown) {
      toast.error(getApiErrorMessage(error, `Failed to download ${type.toUpperCase()} statement.`));
    }
  };

  const formatCurrency = (value: number, currency = 'EGP') => {
    try {
      return new Intl.NumberFormat('en-EG', { style: 'currency', currency, maximumFractionDigits: 2 }).format(value);
    } catch {
      return `${currency} ${value.toFixed(2)}`;
    }
  };

  const sections = useMemo(
    () => splitByCurrency(transactions, currencyTotals.map(ct => ct.currency)),
    [transactions, currencyTotals],
  );
  const mixedCurrencies = sections.length > 1;
  // A running balance only means something on one student's statement.
  const showBalance = Boolean(sid);
  const columnCount = showBalance ? 8 : 7;

  const formatBalance = (value: number, currency: string) => {
    const tone = balanceToneOf(value);
    if (tone === 'settled') return formatCurrency(0, currency);
    return tone === 'credit' ? `${formatCurrency(Math.abs(value), currency)} CR` : formatCurrency(value, currency);
  };

  const getTypeDot = (type: string) => {
    const t = type.toLowerCase();
    if (t.includes('invoice')) return 'is-primary';
    if (t.includes('payment') || t.includes('receipt')) return 'is-success';
    if (t.includes('discount') || t.includes('scholarship')) return 'is-info';
    return 'is-warning';
  };

  return (
    <div className="page-container">
      <PageHeader
        title="Statement of Account"
        subtitle="Search and generate financial statements for students or global transactions."
      />

      <div className="ledger-sheet">
        <form onSubmit={handleSearchSubmit} className="ledger-toolbar" style={{ flexDirection: 'column', alignItems: 'stretch', gap: '14px', padding: '16px 20px' }}>
          <div className="form-grid cols-auto">
            <div className="form-group">
              <label>Student (ID or Name)</label>
              <StudentAutocomplete
                value={sid}
                onChange={setSid}
                placeholder="Search student ID or name..."
              />
            </div>
            <div className="form-group">
              <label>System Ref No</label>
              <input type="text" value={sysRef} onChange={e => setSysRef(e.target.value)} placeholder="e.g. INV-004751" />
            </div>
            <div className="form-group">
              <label>Bank Ref / Desc</label>
              <input type="text" value={bankRef} onChange={e => setBankRef(e.target.value)} placeholder="e.g. CIB or 12345" />
            </div>
            <div className="form-group">
              <label>Term</label>
              <select value={term} onChange={e => setTerm(e.target.value)}>
                <option value="">All Terms</option>
                {lookups.terms.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            </div>
            <div className="form-group">
              <label>Year</label>
              <select value={year} onChange={e => setYear(e.target.value)}>
                <option value="">All Years</option>
                {lookups.years.map(y => <option key={y} value={String(y)}>{y}</option>)}
              </select>
            </div>
          </div>

          <div className="form-actions" style={{ marginTop: 0 }}>
            <button type="submit" className="btn-primary" disabled={loading || (!sid && !sysRef && !bankRef)}>
              {loading ? <span className="spinner-small" /> : <Search size={16} />}
              Search Transactions
            </button>
          </div>
        </form>

        {sid && student && (
          <div className="soa-student-bar animate-fade-in">
            <div className="soa-student-main">
              <div className="soa-student-identity">
                <span className="soa-student-name">{student.name}</span>
                <span className="badge badge-neutral numeric">{student.id}</span>
                {(student.college || student.level) && (
                  <span className="soa-student-tag">
                    <GraduationCap size={13} />
                    {student.college || '—'}
                    {student.level ? ` (${student.level})` : ''}
                    {student.program ? ` · ${student.program}` : ''}
                  </span>
                )}
                {student.is_sponsored && (
                  <span className="badge badge-info">
                    <Award size={12} /> {student.sponsor_name || 'Sponsored'}
                  </span>
                )}
                {student.is_held && (
                  <span className="badge badge-danger">
                    <ShieldAlert size={12} /> Financial Hold
                  </span>
                )}
              </div>
              <div className="row-gap">
                <Link to={`/explorer?sid=${student.id}&tab=attachments`} className="btn-secondary btn-sm soa-profile-link">
                  <Paperclip size={13} /> Attachments
                </Link>
                <Link to={`/explorer?sid=${student.id}`} className="btn-secondary btn-sm soa-profile-link">
                  <ArrowUpRight size={13} /> Full Profile
                </Link>
              </div>
            </div>
            {(student.email || student.mobile || student.nationality) && (
              <div className="soa-student-meta">
                {student.email && (
                  <span className="soa-meta-item">
                    <Mail size={13} /> {student.email}
                  </span>
                )}
                {student.mobile && (
                  <span className="soa-meta-item numeric">
                    <Phone size={13} /> {student.mobile}
                  </span>
                )}
                {student.nationality && (
                  <span className="soa-meta-item">
                    <Globe size={13} /> {student.nationality}
                  </span>
                )}
              </div>
            )}
          </div>
        )}

        {hasSearched && !loading && transactions.length === 0 && (
          <div className="empty-state" style={{ border: 'none', borderRadius: 0 }}>
            <div className="empty-state-icon"><FileText size={20} /></div>
            <h3>No Transactions Found</h3>
            <p>No statement records matched the entered student or reference filters.</p>
          </div>
        )}

        {transactions.length > 0 && (
          <div className="animate-fade-in">
            {sid && (
              <div className="soa-summary-stack">
                {currencyTotals.map(ct => {
                  const tone = balanceToneOf(ct.net_balance);
                  const tag = currencyTotals.length > 1 ? ` · ${ct.currency}` : '';
                  return (
                    <div className="soa-summary-grid" key={ct.currency}>
                      <div className="soa-stat-card">
                        <div className="soa-stat-head">
                          <span className="soa-stat-label"><span className="kpi-dot is-primary" /> Total Debits{tag}</span>
                        </div>
                        <span className="soa-stat-value">{formatCurrency(ct.total_debit, ct.currency)}</span>
                      </div>
                      <div className="soa-stat-card">
                        <div className="soa-stat-head">
                          <span className="soa-stat-label"><span className="kpi-dot is-success" /> Total Credits{tag}</span>
                        </div>
                        <span className="soa-stat-value">{formatCurrency(ct.total_credit, ct.currency)}</span>
                      </div>
                      <div className="soa-stat-card">
                        <div className="soa-stat-head">
                          <span className="soa-stat-label">
                            <span className={`kpi-dot ${tone === 'due' ? 'is-danger' : 'is-success'}`} />
                            {tone === 'due' ? 'Balance Due' : tone === 'credit' ? 'Credit Balance' : 'Net Balance'}{tag}
                          </span>
                          <span className={`soa-stat-pill is-${tone}`}>
                            {tone === 'due' ? 'Payable' : tone === 'credit' ? 'In credit' : 'Settled'}
                          </span>
                        </div>
                        <span className={`soa-stat-value ${tone === 'due' ? 'is-due' : ''}`}>
                          {formatCurrency(Math.abs(ct.net_balance), ct.currency)}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
            <div className="ledger-telemetry">
              <div className="telemetry-metrics">
                <div className="telemetry-metric">
                  <span className="telemetry-label">Transactions</span>
                  <span className="telemetry-value numeric">{transactions.length}</span>
                </div>
              </div>
              {sid && (
                <div className="row-gap">
                  {hasPaymentsAccess() && (
                    <button
                      type="button"
                      className="btn-secondary btn-sm"
                      onClick={async () => {
                        try {
                          await switchToFawryApp(sid);
                        } catch (err: unknown) {
                          toast.error(getApiErrorMessage(err, 'Unable to open student in Student Payments Database.'));
                        }
                      }}
                    >
                      <ArrowUpRight size={14} /> Fawry Payments
                    </button>
                  )}
                  <button type="button" onClick={() => downloadFile('pdf')} className="btn-secondary btn-sm">
                    <FileText size={14} /> PDF
                  </button>
                  <button type="button" onClick={() => downloadFile('excel')} className="btn-secondary btn-sm">
                    <Download size={14} /> Excel
                  </button>
                </div>
              )}
            </div>

            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Ref No</th>
                    <th>Term / Year</th>
                    <th>Type</th>
                    <th>Description</th>
                    <th className="num-col">Debit</th>
                    <th className="num-col">Credit</th>
                    {showBalance && <th className="num-col">Balance</th>}
                  </tr>
                </thead>
                {sections.map(section => {
                  const net = section.debit - section.credit;
                  const tone = balanceToneOf(net);
                  return (
                    <tbody key={section.currency} className={mixedCurrencies ? 'soa-currency-section' : undefined}>
                      {mixedCurrencies && (
                        <tr className="soa-currency-head">
                          <td colSpan={columnCount}>
                            <span className="soa-currency-code">{section.currency}</span>
                            <span className="soa-currency-meta">
                              {section.rows.length} transaction{section.rows.length === 1 ? '' : 's'}
                              {showBalance && (
                                <>
                                  {' · '}
                                  {tone === 'due' ? 'Balance due ' : tone === 'credit' ? 'In credit ' : 'Settled '}
                                  {formatCurrency(Math.abs(net), section.currency)}
                                </>
                              )}
                            </span>
                          </td>
                        </tr>
                      )}
                      {section.rows.map(({ t, balance }, idx) => (
                        <tr key={`${section.currency}-${idx}`}>
                          <td className="numeric">{t.Date}</td>
                          <td className="numeric">
                            <strong>{t['Ref No']}</strong>
                            {t['Payment Ref'] && hasPaymentsAccess() && (
                              <button
                                type="button"
                                className="soa-receipt-chip"
                                title={`Open ${t['Payment Source'] === 'bm' ? 'BM deposit' : 'Fawry receipt'} #${t['Payment Ref']} in Student Payments Database`}
                                onClick={async () => {
                                  try {
                                    await switchToFawryApp({
                                      paymentRef: t['Payment Ref'] || undefined,
                                      paymentSource: t['Payment Source'] || 'fawry',
                                    });
                                  } catch (err: unknown) {
                                    toast.error(getApiErrorMessage(err, 'Unable to open receipt in Student Payments Database.'));
                                  }
                                }}
                              >
                                {t['Payment Source'] === 'bm' ? 'BM' : 'Fawry'} #{t['Payment Ref']} <ArrowUpRight size={11} />
                              </button>
                            )}
                          </td>
                          <td>{t.Term} {t.Year}</td>
                          <td><span className="badge badge-neutral"><span className={`kpi-dot ${getTypeDot(t.Type)}`} />{t.Type}</span></td>
                          <td>{t.Description}</td>
                          <td className={`num-col numeric ${t.Debit > 0 ? 'soa-amount' : 'text-muted'}`}>
                            {t.Debit > 0 ? formatCurrency(t.Debit, section.currency) : '—'}
                          </td>
                          <td className={`num-col numeric ${t.Credit > 0 ? 'soa-amount' : 'text-muted'}`}>
                            {t.Credit > 0 ? formatCurrency(t.Credit, section.currency) : '—'}
                          </td>
                          {showBalance && (
                            <td className="num-col numeric soa-running">{formatBalance(balance, section.currency)}</td>
                          )}
                        </tr>
                      ))}
                      {showBalance && (
                        <tr className="soa-table-totals">
                          <td colSpan={5} style={{ textAlign: 'right' }}>
                            {mixedCurrencies ? `TOTALS (${section.currency})` : 'TOTALS'}
                          </td>
                          <td className="num-col numeric">{formatCurrency(section.debit, section.currency)}</td>
                          <td className="num-col numeric">{formatCurrency(section.credit, section.currency)}</td>
                          <td className={`num-col numeric ${tone === 'due' ? 'soa-balance-due' : ''}`}>
                            {formatBalance(net, section.currency)}
                          </td>
                        </tr>
                      )}
                    </tbody>
                  );
                })}
              </table>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
