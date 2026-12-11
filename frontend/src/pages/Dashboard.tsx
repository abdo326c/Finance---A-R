import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import axios from 'axios';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Award,
  Building2,
  CalendarClock,
  CheckCircle2,
  Coins,
  ExternalLink,
  Handshake,
  Landmark,
  Layers,
  RotateCcw,
  ShieldAlert,
  Users,
  Wallet,
} from 'lucide-react';
import './Dashboard.css';
import { api, cachedGet } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import { WORKSPACE_CHANGE_EVENT } from '../utils/workspace';
import PageHeader from '../components/PageHeader';

interface StandingBucket {
  count: number;
  balance_egp: number;
  billed_egp: number;
  collected_egp: number;
}

interface CurrencySummaryItem {
  currency: string;
  students: number;
  gross_billed: number;
  discounts: number;
  net_expected: number;
  payments: number;
  net_balance: number;
  collection_rate: number;
  students_owing: number;
  total_owing: number;
  students_credit: number;
  total_credit: number;
}

interface TopDebtor {
  student_id: number;
  name: string;
  college: string | null;
  level: string | null;
  net_billed: number;
  paid: number;
  net_balance: number;
  currency_balances: Record<string, number>;
  is_sponsored: boolean;
  sponsor_name: string | null;
  has_hold: boolean;
  is_disputed: boolean;
}

interface CollegeRow {
  College: string | null;
  Students: number;
  Students_Owing?: number;
  UG_Count?: number;
  PG_Count?: number;
  Tuition_Billed: number;
  Other_Fees?: number;
  Discounts: number;
  Net_Receivable?: number;
  Payments: number;
  Net_Balance: number;
  Collection_Rate?: number;
  Discount_Rate?: number;
}

export interface DashboardData {
  metrics: {
    gross_billed: number;
    total_discounts: number;
    total_payments: number;
    net_balance: number;
    net_adjustments: number;
    total_students: number;
    ug_count?: number;
    pg_count?: number;
    active_count: number;
  };
  usd_to_egp?: number;
  breakdown: CollegeRow[];
  currency_summary?: CurrencySummaryItem[];
  account_standing?: {
    settled: StandingBucket;
    partial: StandingBucket;
    unpaid: StandingBucket;
    credit: StandingBucket;
    no_activity: StandingBucket;
  };
  balance_tiers?: Array<{ label: string; count: number; balance_egp: number }>;
  top_debtors?: TopDebtor[];
  payment_channels?: {
    fawry: { count: number; amount_egp: number };
    bm: { count: number; amount_egp: number; amount_usd: number };
    ledger: { amount_egp: number };
  };
  scholarship_breakdown?: Array<{
    name: string;
    student_count: number;
    amount_egp: number;
    share_of_discounts_pct: number;
    share_of_gross_pct: number;
  }>;
  monthly_cashflow?: Array<{
    month: string;
    net_billed: number;
    collected: number;
    payment_count: number;
  }>;
  controls?: {
    holds_count: number;
    holds_balance: number;
    disputes_count: number;
    disputes_balance: number;
  };
  sponsors_summary?: {
    active_sponsors: number;
    balances_by_currency: Record<string, number>;
    top_sponsors: Array<{
      id: number;
      name: string;
      sponsor_type: string;
      balances: Record<string, number>;
    }>;
  };
}

type SortKey =
  | 'College'
  | 'Students'
  | 'Students_Owing'
  | 'Gross_Billed'
  | 'Discounts'
  | 'Net_Receivable'
  | 'Payments'
  | 'Collection_Rate'
  | 'Net_Balance';

const fmtNum = (value: number) =>
  new Intl.NumberFormat('en-EG', { maximumFractionDigits: 0 }).format(value || 0);

const fmtCur = (value: number, cur = 'EGP') => `${cur} ${fmtNum(value)}`;

const fmtMonth = (ym: string) => {
  const [y, m] = ym.split('-');
  const dt = new Date(Number(y), Number(m) - 1, 1);
  if (Number.isNaN(dt.getTime())) return ym;
  return dt.toLocaleDateString('en-US', { month: 'short', year: 'numeric' });
};

const rateTone = (pct: number) => (pct >= 85 ? 'is-good' : pct >= 50 ? 'is-mid' : 'is-low');

export default function Dashboard() {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const [data, setData] = useState<DashboardData | null>(null);
  const [loading, setLoading] = useState(true);
  const [ppAlarms, setPpAlarms] = useState<{ apply_hold_count: number; remove_hold_count: number }>({
    apply_hold_count: 0,
    remove_hold_count: 0,
  });

  useEffect(() => {
    let active = true;
    const loadAlarms = () => {
      Promise.resolve(api.get<{ apply_hold_count?: number; remove_hold_count?: number }>('/api/payment-plans/alarms/summary'))
        .then((res) => {
          if (!active || !res?.data) return;
          setPpAlarms({
            apply_hold_count: Number(res.data.apply_hold_count || 0),
            remove_hold_count: Number(res.data.remove_hold_count || 0),
          });
        })
        .catch(() => {});
    };
    loadAlarms();
    window.addEventListener('ar-payment-plan-alarms-refresh', loadAlarms);
    window.addEventListener(WORKSPACE_CHANGE_EVENT, loadAlarms);
    return () => {
      active = false;
      window.removeEventListener('ar-payment-plan-alarms-refresh', loadAlarms);
      window.removeEventListener(WORKSPACE_CHANGE_EVENT, loadAlarms);
    };
  }, []);

  const defaultTerm = lookups.active_term || 'All Terms';
  const defaultYear = lookups.active_tx_year ? String(lookups.active_tx_year) : 'All Years';
  const [termOverride, setTermOverride] = useState<string | null>(null);
  const [yearOverride, setYearOverride] = useState<string | null>(null);
  const term = termOverride ?? defaultTerm;
  const year = yearOverride ?? defaultYear;
  const [college, setCollege] = useState('All Colleges');
  const [level, setLevel] = useState('All Levels');
  const [sortKey, setSortKey] = useState<SortKey>('Net_Balance');
  const [sortDesc, setSortDesc] = useState(true);

  const yearOptions = useMemo(() => {
    const set = new Set<number>(lookups.years || []);
    if (lookups.active_tx_year) set.add(lookups.active_tx_year);
    return Array.from(set).sort((a, b) => b - a);
  }, [lookups.years, lookups.active_tx_year]);

  useEffect(() => {
    const controller = new AbortController();
    const loadMetrics = async () => {
      setLoading(true);
      try {
        const result = await cachedGet<DashboardData>(
          '/api/dashboard/metrics',
          { params: { term, year, college, level }, signal: controller.signal },
          30_000,
        );
        if (!controller.signal.aborted) setData(result);
      } catch (error: unknown) {
        if (axios.isCancel(error) || controller.signal.aborted) return;
        console.error('Error fetching dashboard data', error);
        toast.error(getApiErrorMessage(error, 'Failed to load dashboard metrics.'));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    void loadMetrics();
    return () => {
      controller.abort();
    };
  }, [term, year, college, level, toast]);

  const hasFilters =
    term !== defaultTerm || year !== defaultYear || college !== 'All Colleges' || level !== 'All Levels';

  const resetFilters = () => {
    setTermOverride(null);
    setYearOverride(null);
    setCollege('All Colleges');
    setLevel('All Levels');
  };

  const breakdown = useMemo(() => data?.breakdown ?? [], [data?.breakdown]);

  const sortedBreakdown = useMemo(() => {
    const valOf = (r: CollegeRow, k: SortKey): number | string => {
      if (k === 'College') return (r.College || 'ZZZ').toLowerCase();
      if (k === 'Gross_Billed') return (r.Tuition_Billed || 0) + (r.Other_Fees || 0);
      if (k === 'Net_Receivable') {
        return r.Net_Receivable ?? (r.Tuition_Billed || 0) + (r.Other_Fees || 0) - (r.Discounts || 0);
      }
      if (k === 'Collection_Rate') {
        if (r.Collection_Rate !== undefined) return r.Collection_Rate;
        const nr = Math.max((r.Tuition_Billed || 0) - (r.Discounts || 0), 0);
        return nr > 0 ? ((r.Payments || 0) / nr) * 100 : 0;
      }
      return Number(r[k] ?? 0);
    };
    return [...breakdown].sort((a, b) => {
      const av = valOf(a, sortKey);
      const bv = valOf(b, sortKey);
      if (typeof av === 'string' && typeof bv === 'string') {
        return sortDesc ? bv.localeCompare(av) : av.localeCompare(bv);
      }
      return sortDesc ? Number(bv) - Number(av) : Number(av) - Number(bv);
    });
  }, [breakdown, sortKey, sortDesc]);

  const toggleSort = (key: SortKey) => {
    if (sortKey === key) setSortDesc((d) => !d);
    else {
      setSortKey(key);
      setSortDesc(key !== 'College');
    }
  };

  const sortArrow = (key: SortKey) => {
    if (sortKey !== key) return <ArrowUpDown size={11} className="dash-sort-idle" />;
    return sortDesc ? <ArrowDown size={11} /> : <ArrowUp size={11} />;
  };

  const totals = breakdown.reduce(
    (acc, row) => {
      const grossRow = (row.Tuition_Billed || 0) + (row.Other_Fees || 0);
      const netRec = row.Net_Receivable ?? grossRow - (row.Discounts || 0);
      return {
        Students: acc.Students + (row.Students || 0),
        Students_Owing: acc.Students_Owing + (row.Students_Owing || 0),
        Gross_Billed: acc.Gross_Billed + grossRow,
        Discounts: acc.Discounts + (row.Discounts || 0),
        Net_Receivable: acc.Net_Receivable + netRec,
        Payments: acc.Payments + (row.Payments || 0),
        Net_Balance: acc.Net_Balance + (row.Net_Balance || 0),
      };
    },
    {
      Students: 0,
      Students_Owing: 0,
      Gross_Billed: 0,
      Discounts: 0,
      Net_Receivable: 0,
      Payments: 0,
      Net_Balance: 0,
    },
  );
  const overallCollectionPct =
    totals.Net_Receivable > 0 ? Math.round((totals.Payments / totals.Net_Receivable) * 1000) / 10 : 0;

  const gross = data?.metrics.gross_billed || 0;
  const collected = data?.metrics.total_payments || 0;
  const discounts = data?.metrics.total_discounts || 0;
  const netExpected = Math.max(gross - discounts, 0);
  const collectionPct = netExpected > 0 ? Math.round((collected / netExpected) * 1000) / 10 : 0;
  const discountPct = gross > 0 ? ((discounts / gross) * 100).toFixed(1) : '0.0';

  const standing = data?.account_standing;
  const activeAccountsCount = standing
    ? standing.settled.count + standing.partial.count + standing.unpaid.count + standing.credit.count
    : 0;
  const owingCount = standing ? standing.partial.count + standing.unpaid.count : 0;
  const creditCount = standing ? standing.credit.count : 0;

  const standingRows = standing
    ? [
        { key: 'settled', label: 'Settled', cls: 'is-settled', hint: 'Balance ≤ 1 EGP', ...standing.settled },
        { key: 'partial', label: 'Partially Paid', cls: 'is-partial', hint: 'Some payment posted', ...standing.partial },
        { key: 'unpaid', label: 'Unpaid', cls: 'is-unpaid', hint: 'No payment posted', ...standing.unpaid },
        { key: 'credit', label: 'Credit Balance', cls: 'is-credit', hint: 'Overpaid / advance', ...standing.credit },
      ]
    : [];

  const channels = data?.payment_channels;
  const channelTotal =
    (channels?.fawry.amount_egp || 0) + (channels?.bm.amount_egp || 0) + (channels?.ledger.amount_egp || 0);
  const channelRows = channels
    ? [
        {
          key: 'fawry',
          label: 'Fawry Live Sync',
          meta: `${channels.fawry.count.toLocaleString()} tx`,
          amount: channels.fawry.amount_egp,
          cls: 'is-primary',
        },
        {
          key: 'bm',
          label: 'Banque Misr (USD)',
          meta: `${channels.bm.count.toLocaleString()} dep · ${fmtCur(channels.bm.amount_usd, 'USD')}`,
          amount: channels.bm.amount_egp,
          cls: 'is-info',
        },
        {
          key: 'ledger',
          label: 'Direct / A/R Ledger',
          meta: 'Manual, bulk & PC',
          amount: channels.ledger.amount_egp,
          cls: 'is-success',
        },
      ]
    : [];

  const currencySummary = data?.currency_summary ?? [];
  const hasUsd = currencySummary.some((c) => c.currency === 'USD');
  const balanceTiers = data?.balance_tiers ?? [];
  const maxTierBalance = Math.max(...balanceTiers.map((t) => t.balance_egp), 1);
  const topDebtors = data?.top_debtors ?? [];
  const scholarships = data?.scholarship_breakdown ?? [];
  const monthlyCashflow = data?.monthly_cashflow ?? [];
  const maxMonthAmt = Math.max(...monthlyCashflow.flatMap((m) => [m.net_billed, m.collected]), 1);
  const controls = data?.controls;
  const sponsorsSummary = data?.sponsors_summary;
  const sponsorBalEntries = Object.entries(sponsorsSummary?.balances_by_currency ?? {});

  return (
    <div className="page-container">
      <PageHeader
        title="Student Accounts Overview"
        subtitle="Live tuition receivables, student payment standing, currency exposure, and risk controls."
      />

      <div className="card dash-filter-card">
        <div className="filter-bar">
          <div className="form-group">
            <label htmlFor="dash-term">Term</label>
            <select id="dash-term" value={term} onChange={(e) => setTermOverride(e.target.value)}>
              <option value="All Terms">All Terms</option>
              {lookups.terms.map((t: string) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>
          </div>

          <div className="form-group">
            <label htmlFor="dash-year">Academic Year</label>
            <select id="dash-year" value={year} onChange={(e) => setYearOverride(e.target.value)}>
              <option value="All Years">All Years</option>
              {yearOptions.map((y: number) => (
                <option key={y} value={y}>{y}</option>
              ))}
            </select>
          </div>

          <div className="form-group">
            <label htmlFor="dash-college">College</label>
            <select id="dash-college" value={college} onChange={(e) => setCollege(e.target.value)}>
              <option value="All Colleges">All Colleges</option>
              {lookups.colleges.map((c: string) => (
                <option key={c} value={c}>{c}</option>
              ))}
            </select>
          </div>

          <div className="form-group">
            <label htmlFor="dash-level">Level</label>
            <select id="dash-level" value={level} onChange={(e) => setLevel(e.target.value)}>
              <option value="All Levels">All Levels</option>
              {(lookups.levels || ['UG', 'PG']).map((l: string) => (
                <option key={l} value={l}>
                  {l === 'PG' ? 'PG (Postgraduate)' : l === 'UG' ? 'UG (Undergraduate)' : l}
                </option>
              ))}
            </select>
          </div>

          {hasFilters && (
            <button type="button" className="btn-ghost" onClick={resetFilters}>
              <RotateCcw size={14} />
              Reset
            </button>
          )}

          {hasUsd && data?.usd_to_egp ? (
            <div className="dash-fx-pill" title="Reporting exchange rate used for combined EGP totals">
              <Coins size={13} />
              <span>1 USD = {data.usd_to_egp.toFixed(2)} EGP</span>
            </div>
          ) : null}
        </div>
      </div>

      {loading ? (
        <div className="dash-loading card">
          <div className="spinner-large" />
          <p>Loading student accounts ledger...</p>
        </div>
      ) : data ? (
        <div className="dash-stack">
          {(ppAlarms.apply_hold_count > 0 || ppAlarms.remove_hold_count > 0) && (
            <div
              className="card"
              style={{
                padding: '0.72rem 1rem',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: '0.75rem',
                flexWrap: 'wrap',
                borderColor: ppAlarms.apply_hold_count > 0 ? 'var(--danger-border)' : 'var(--success-border)',
                background: ppAlarms.apply_hold_count > 0 ? 'var(--danger-bg)' : 'var(--success-bg)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem', fontSize: '0.84rem' }}>
                <CalendarClock size={17} />
                <span>
                  <strong>PowerCampus Hold Action Required:</strong>{' '}
                  {ppAlarms.apply_hold_count > 0 && `${ppAlarms.apply_hold_count} student(s) overdue — Apply Hold`}
                  {ppAlarms.apply_hold_count > 0 && ppAlarms.remove_hold_count > 0 && ' · '}
                  {ppAlarms.remove_hold_count > 0 && `${ppAlarms.remove_hold_count} student(s) paid — Remove Hold`}
                </span>
              </div>
              <Link to="/payment-plans" className="btn btn-primary btn-sm">
                Open PowerCampus Queue
              </Link>
            </div>
          )}
          {/* 1. Executive KPI Strip */}
          <div className="dash-kpi-strip">
            <div className="stat-card dash-kpi-card">
              <div className="kpi-top">
                <span className="kpi-label-row">
                  <span className="kpi-dot is-primary" />
                  <span className="kpi-label">Net Receivable</span>
                </span>
                <Landmark size={15} className="dash-kpi-icon" />
              </div>
              <div className="kpi-value">{fmtCur(netExpected)}</div>
              <div className="kpi-sub">
                Gross {fmtCur(gross)} · Scholarships {fmtCur(discounts)} ({discountPct}%)
              </div>
            </div>

            <div className="stat-card dash-kpi-card">
              <div className="kpi-top">
                <span className="kpi-label-row">
                  <span className="kpi-dot is-success" />
                  <span className="kpi-label">Total Collected</span>
                </span>
                <span className={`dash-rate-pill ${rateTone(collectionPct)}`}>{collectionPct}%</span>
              </div>
              <div className="kpi-value text-success">{fmtCur(collected)}</div>
              <div className="kpi-sub">
                {data.metrics.total_students.toLocaleString()} students ({data.metrics.active_count.toLocaleString()} active · UG{' '}
                {(data.metrics.ug_count ?? 0).toLocaleString()} / PG {(data.metrics.pg_count ?? 0).toLocaleString()})
              </div>
            </div>

            <div className="stat-card dash-kpi-card">
              <div className="kpi-top">
                <span className="kpi-label-row">
                  <span className={`kpi-dot ${data.metrics.net_balance > 0 ? 'is-danger' : 'is-success'}`} />
                  <span className="kpi-label">Open Balance Due</span>
                </span>
                <Wallet size={15} className="dash-kpi-icon" />
              </div>
              <div className={`kpi-value ${data.metrics.net_balance > 0 ? 'text-danger' : 'text-success'}`}>
                {fmtCur(data.metrics.net_balance)}
              </div>
              <div className="kpi-sub">
                {owingCount.toLocaleString()} owing · {creditCount.toLocaleString()} in credit
              </div>
            </div>

            <div className="stat-card dash-kpi-card">
              <div className="kpi-top">
                <span className="kpi-label-row">
                  <span className="kpi-dot is-warning" />
                  <span className="kpi-label">Controls &amp; Sponsors</span>
                </span>
                <ShieldAlert size={15} className="dash-kpi-icon" />
              </div>
              <div className="dash-controls-rows">
                <div className="dash-control-line">
                  <span className="dash-control-key">Financial Holds</span>
                  <span className="dash-control-val">
                    <b>{controls?.holds_count ?? 0}</b> ({fmtCur(controls?.holds_balance ?? 0)})
                  </span>
                </div>
                <div className="dash-control-line">
                  <span className="dash-control-key">Disputed Ledgers</span>
                  <span className="dash-control-val">
                    <b>{controls?.disputes_count ?? 0}</b> ({fmtCur(controls?.disputes_balance ?? 0)})
                  </span>
                </div>
                <div className="dash-control-line">
                  <Link to="/sponsors" className="dash-control-link">
                    Sponsor Open Bal
                  </Link>
                  <span className="dash-control-val">
                    {sponsorBalEntries.length > 0
                      ? sponsorBalEntries.map(([cur, amt]) => fmtCur(amt, cur)).join(' · ')
                      : 'Settled'}
                  </span>
                </div>
              </div>
            </div>
          </div>

          {breakdown.length === 0 && topDebtors.length === 0 ? (
            <div className="empty-state card">
              <div className="empty-state-icon">
                <Users size={20} />
              </div>
              <h3>No Student Ledger Activity Matched</h3>
              <p>
                {hasFilters
                  ? 'Try clearing or widening the term, academic year, college, or level filter.'
                  : 'Student account analytics will populate once registration invoices or payments are recorded.'}
              </p>
              {hasFilters && (
                <div className="empty-state-actions">
                  <button type="button" className="btn-secondary" onClick={resetFilters}>
                    Clear Filters
                  </button>
                </div>
              )}
            </div>
          ) : (
            <>
              {/* 2. Native Currency Exposure */}
              {currencySummary.length > 0 && (
                <section className="card dash-section">
                  <div className="card-header dash-section-hdr">
                    <div>
                      <h2 className="card-title"><Coins size={16} /> Native Currency Ledgers</h2>
                      <p className="dash-section-sub">
                        EGP and USD student balances tracked separately without cross-currency netting.
                      </p>
                    </div>
                  </div>
                  <div className={`dash-currency-grid ${currencySummary.length === 1 ? 'is-single' : ''}`}>
                    {currencySummary.map((cs) => (
                      <div key={cs.currency} className="dash-currency-card">
                        <div className="dash-currency-head">
                          <span className={`dash-cur-badge ${cs.currency === 'USD' ? 'is-usd' : 'is-egp'}`}>
                            {cs.currency} Ledger
                          </span>
                          <span className="dash-cur-meta">
                            {cs.students.toLocaleString()} students · {cs.students_owing.toLocaleString()} owing
                          </span>
                          <span className={`dash-rate-pill ${rateTone(cs.collection_rate)}`}>
                            {cs.collection_rate}% collected
                          </span>
                        </div>
                        <div className="dash-currency-metrics">
                          <div>
                            <span className="dash-mini-label">Billed</span>
                            <span className="dash-mini-val">{fmtCur(cs.gross_billed, cs.currency)}</span>
                          </div>
                          <div>
                            <span className="dash-mini-label">Scholarships</span>
                            <span className="dash-mini-val">{fmtCur(cs.discounts, cs.currency)}</span>
                          </div>
                          <div>
                            <span className="dash-mini-label">Collected</span>
                            <span className="dash-mini-val text-success">{fmtCur(cs.payments, cs.currency)}</span>
                          </div>
                          <div>
                            <span className="dash-mini-label">Open Balance</span>
                            <span className={`dash-mini-val ${cs.net_balance > 0 ? 'text-danger' : 'text-success'}`}>
                              {fmtCur(cs.net_balance, cs.currency)}
                            </span>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                </section>
              )}

              {/* 3. Operational Intelligence: Account Standing & Payment Channels / Cashflow */}
              <div className="dash-two-col">
                <section className="card dash-section">
                  <div className="card-header dash-section-hdr">
                    <div>
                      <h2 className="card-title"><Users size={16} /> Student Account Standing</h2>
                      <p className="dash-section-sub">
                        {activeAccountsCount.toLocaleString()} accounts with activity
                        {standing?.no_activity.count
                          ? ` · ${standing.no_activity.count.toLocaleString()} with zero activity`
                          : ''}
                      </p>
                    </div>
                  </div>

                  {activeAccountsCount > 0 ? (
                    <div className="dash-standing-bar" role="img" aria-label="Student account standing distribution">
                      {standingRows.map((row) => {
                        const pct = (row.count / activeAccountsCount) * 100;
                        if (pct <= 0) return null;
                        return (
                          <div
                            key={row.key}
                            className={`dash-standing-seg ${row.cls}`}
                            style={{ width: `${pct}%` }}
                            title={`${row.label}: ${row.count} students (${pct.toFixed(1)}%)`}
                          />
                        );
                      })}
                    </div>
                  ) : null}

                  <div className="dash-standing-list">
                    {standingRows.map((row) => {
                      const share = activeAccountsCount > 0 ? Math.round((row.count / activeAccountsCount) * 100) : 0;
                      return (
                        <div key={row.key} className="dash-standing-row">
                          <div className="dash-standing-name">
                            <span className={`dash-dot ${row.cls}`} />
                            <div>
                              <span className="dash-row-title">{row.label}</span>
                              <span className="dash-row-hint">{row.hint}</span>
                            </div>
                          </div>
                          <div className="dash-standing-nums">
                            <span className="dash-standing-count">
                              {row.count.toLocaleString()} <span className="dash-muted">({share}%)</span>
                            </span>
                            <span className="dash-standing-amt">{fmtCur(row.balance_egp)}</span>
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  {balanceTiers.some((t) => t.count > 0) && (
                    <div className="dash-tiers-box">
                      <div className="dash-subhdr">
                        <Layers size={13} /> Open Receivable Concentration
                      </div>
                      <div className="dash-tiers-list">
                        {balanceTiers.map((tier) => (
                          <div key={tier.label} className="dash-tier-row">
                            <span className="dash-tier-label">{tier.label}</span>
                            <div className="dash-bar-track">
                              <div
                                className="dash-bar-fill is-danger"
                                style={{ width: `${Math.max((tier.balance_egp / maxTierBalance) * 100, tier.count > 0 ? 3 : 0)}%` }}
                              />
                            </div>
                            <span className="dash-tier-meta">
                              {tier.count} · {fmtCur(tier.balance_egp)}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </section>

                <section className="card dash-section">
                  <div className="card-header dash-section-hdr">
                    <div>
                      <h2 className="card-title"><Wallet size={16} /> Collections by Channel</h2>
                      <p className="dash-section-sub">How tuition &amp; fees were collected across payment pipelines.</p>
                    </div>
                  </div>

                  <div className="dash-channel-list">
                    {channelRows.map((ch) => {
                      const pct = channelTotal > 0 ? Math.round((ch.amount / channelTotal) * 1000) / 10 : 0;
                      return (
                        <div key={ch.key} className="dash-channel-item">
                          <div className="dash-channel-top">
                            <div>
                              <span className="dash-row-title">{ch.label}</span>
                              <span className="dash-row-hint">{ch.meta}</span>
                            </div>
                            <div className="dash-channel-right">
                              <span className="dash-channel-amt">{fmtCur(ch.amount)}</span>
                              <span className="dash-muted">{pct}%</span>
                            </div>
                          </div>
                          <div className="dash-bar-track">
                            <div className={`dash-bar-fill ${ch.cls}`} style={{ width: `${Math.min(pct, 100)}%` }} />
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  <div className="dash-cadence-box">
                    <div className="dash-subhdr">
                      <CalendarClock size={13} /> Recent Monthly Billing vs. Collection
                    </div>
                    {monthlyCashflow.length === 0 ? (
                      <p className="dash-muted" style={{ fontSize: '0.82rem' }}>No dated activity in this filter.</p>
                    ) : (
                      <div className="dash-cadence-list">
                        {monthlyCashflow.map((m) => (
                          <div key={m.month} className="dash-cadence-row">
                            <span className="dash-cadence-month">{fmtMonth(m.month)}</span>
                            <div className="dash-cadence-bars">
                              <div className="dash-cadence-bar-row">
                                <span className="dash-cadence-tag">Billed</span>
                                <div className="dash-bar-track">
                                  <div
                                    className="dash-bar-fill is-primary"
                                    style={{ width: `${Math.max((Math.max(m.net_billed, 0) / maxMonthAmt) * 100, m.net_billed > 0 ? 3 : 0)}%` }}
                                  />
                                </div>
                                <span className="dash-cadence-val">{fmtNum(m.net_billed)}</span>
                              </div>
                              <div className="dash-cadence-bar-row">
                                <span className="dash-cadence-tag">Paid</span>
                                <div className="dash-bar-track">
                                  <div
                                    className="dash-bar-fill is-success"
                                    style={{ width: `${Math.max((Math.max(m.collected, 0) / maxMonthAmt) * 100, m.collected > 0 ? 3 : 0)}%` }}
                                  />
                                </div>
                                <span className="dash-cadence-val text-success">
                                  {fmtNum(m.collected)}
                                  {m.payment_count > 0 ? ` (${m.payment_count})` : ''}
                                </span>
                              </div>
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </section>
              </div>

              {/* 4. Scholarships & Sponsor Receivables (balanced 2-col row) */}
              <div className="dash-two-col">
                <section className="card dash-section">
                  <div className="card-header dash-section-hdr">
                    <div>
                      <h2 className="card-title"><Award size={16} /> Scholarship &amp; Discount Impact</h2>
                      <p className="dash-section-sub">Top waivers &amp; grants reducing gross tuition.</p>
                    </div>
                    <Link to="/scholarships" className="dash-inline-link">Manage</Link>
                  </div>
                  {scholarships.length === 0 ? (
                    <p className="dash-muted" style={{ fontSize: '0.84rem' }}>No scholarships posted in this scope.</p>
                  ) : (
                    <div className="dash-sch-list">
                      {scholarships.map((s) => (
                        <div key={s.name} className="dash-sch-item">
                          <div className="dash-sch-top">
                            <span className="dash-row-title">{s.name}</span>
                            <span className="dash-sch-amt">{fmtCur(s.amount_egp)}</span>
                          </div>
                          <div className="dash-sch-meta">
                            <span>{s.student_count.toLocaleString()} student{s.student_count === 1 ? '' : 's'}</span>
                            <span>{s.share_of_gross_pct}% of gross ({s.share_of_discounts_pct}% of discounts)</span>
                          </div>
                          <div className="dash-bar-track">
                            <div className="dash-bar-fill is-warning" style={{ width: `${Math.min(s.share_of_discounts_pct, 100)}%` }} />
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </section>

                <section className="card dash-section">
                  <div className="card-header dash-section-hdr">
                    <div>
                      <h2 className="card-title"><Handshake size={16} /> Open Sponsor Receivables</h2>
                      <p className="dash-section-sub">
                        {sponsorsSummary?.active_sponsors ?? 0} active sponsor accounts
                      </p>
                    </div>
                    <Link to="/sponsors" className="dash-inline-link">View all</Link>
                  </div>
                  {!sponsorsSummary || sponsorsSummary.top_sponsors.length === 0 ? (
                    <p className="dash-muted" style={{ fontSize: '0.84rem' }}>All sponsor accounts are settled.</p>
                  ) : (
                    <div className="dash-sponsor-list">
                      {sponsorsSummary.top_sponsors.map((sp) => (
                        <Link key={sp.id} to={`/sponsors?id=${sp.id}`} className="dash-sponsor-row">
                          <div>
                            <span className="dash-row-title">{sp.name}</span>
                            <span className="dash-row-hint">{sp.sponsor_type}</span>
                          </div>
                          <div className="dash-sponsor-bals">
                            {Object.entries(sp.balances)
                              .filter(([, v]) => v > 0.005)
                              .map(([cur, v]) => (
                                <span key={cur} className="dash-sponsor-amt">{fmtCur(v, cur)}</span>
                              ))}
                          </div>
                        </Link>
                      ))}
                    </div>
                  )}
                </section>
              </div>

              {/* 5. Top Outstanding Student Balances (full-width ledger) */}
              <section className="ledger-sheet">
                <div className="ledger-telemetry">
                  <span className="card-title"><AlertTriangle size={15} /> Top Outstanding Student Balances</span>
                  <Link to="/explorer" className="dash-inline-link">
                    Student Explorer <ExternalLink size={12} />
                  </Link>
                </div>
                {topDebtors.length === 0 ? (
                  <div className="dash-inline-empty">
                    <CheckCircle2 size={18} className="text-success" />
                    <span>No open student balances due in this filter.</span>
                  </div>
                ) : (
                  <div className="table-wrapper">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Student</th>
                          <th>College</th>
                          <th className="num-col">Net Billed</th>
                          <th className="num-col">Paid</th>
                          <th className="num-col">Open Balance</th>
                        </tr>
                      </thead>
                      <tbody>
                        {topDebtors.map((d) => (
                          <tr key={d.student_id}>
                            <td>
                              <div className="dash-debtor-cell">
                                <Link to={`/statement?sid=${d.student_id}`} className="dash-student-link">
                                  <span className="mono">{d.student_id}</span> · {d.name}
                                </Link>
                                <div className="dash-badge-row">
                                  {d.has_hold && <span className="badge badge-danger">Hold</span>}
                                  {d.is_disputed && <span className="badge badge-warning">Disputed</span>}
                                  {d.is_sponsored && (
                                    <span className="badge badge-info" title={d.sponsor_name || 'Sponsored'}>
                                      {d.sponsor_name || 'Sponsored'}
                                    </span>
                                  )}
                                </div>
                              </div>
                            </td>
                            <td>
                              {d.college || '—'}
                              {d.level ? <span className="dash-muted"> · {d.level}</span> : null}
                            </td>
                            <td className="num-col">{fmtNum(d.net_billed)}</td>
                            <td className="num-col text-success">{fmtNum(d.paid)}</td>
                            <td className="num-col">
                              <span className="text-danger" style={{ fontWeight: 700 }}>
                                {fmtCur(d.net_balance)}
                              </span>
                              {d.currency_balances?.USD ? (
                                <div className="dash-sub-cur">{fmtCur(d.currency_balances.USD, 'USD')}</div>
                              ) : null}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>

              {/* 5. Interactive College Collection Performance Table */}
              <div className="ledger-sheet">
                <div className="ledger-telemetry">
                  <span className="card-title">
                    <Building2 size={15} /> College Collection Performance
                  </span>
                  <div className="telemetry-group">
                    <span className="dash-muted" style={{ fontSize: '0.78rem' }}>
                      Click a column to sort · Click a row to filter by college
                    </span>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Colleges:</span>
                      <span className="telemetry-value">{breakdown.length}</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Collection:</span>
                      <span className="telemetry-value">{overallCollectionPct}%</span>
                    </div>
                  </div>
                </div>
                <div className="table-wrapper">
                  <table className="data-table dash-college-table">
                    <thead>
                      <tr>
                        <th>
                          <button type="button" className="dash-sort-btn" onClick={() => toggleSort('College')}>
                            College {sortArrow('College')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Students')}>
                            Students {sortArrow('Students')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Students_Owing')}>
                            Owing {sortArrow('Students_Owing')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Gross_Billed')}>
                            Gross Billed {sortArrow('Gross_Billed')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Discounts')}>
                            Scholarships {sortArrow('Discounts')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Net_Receivable')}>
                            Net Receivable {sortArrow('Net_Receivable')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Payments')}>
                            Collected {sortArrow('Payments')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Collection_Rate')}>
                            Collection % {sortArrow('Collection_Rate')}
                          </button>
                        </th>
                        <th className="num-col">
                          <button type="button" className="dash-sort-btn is-num" onClick={() => toggleSort('Net_Balance')}>
                            Net Balance {sortArrow('Net_Balance')}
                          </button>
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {sortedBreakdown.map((row) => {
                        const colName = row.College || 'Unassigned';
                        const grossRow = (row.Tuition_Billed || 0) + (row.Other_Fees || 0);
                        const netRec = row.Net_Receivable ?? grossRow - (row.Discounts || 0);
                        const rate =
                          row.Collection_Rate ?? (netRec > 0 ? Math.round(((row.Payments || 0) / netRec) * 1000) / 10 : 0);
                        const isSelected = row.College && college === row.College;
                        return (
                          <tr
                            key={colName}
                            className={`dash-college-row ${isSelected ? 'is-selected' : ''}`}
                            onClick={() => {
                              if (!row.College) return;
                              setCollege((prev) => (prev === row.College ? 'All Colleges' : row.College!));
                            }}
                          >
                            <td>
                              <span style={{ fontWeight: 600 }}>{colName}</span>
                              {row.UG_Count !== undefined && row.PG_Count !== undefined ? (
                                <span className="dash-col-split">
                                  UG {row.UG_Count} · PG {row.PG_Count}
                                </span>
                              ) : null}
                            </td>
                            <td className="num-col">{fmtNum(row.Students)}</td>
                            <td className="num-col">{fmtNum(row.Students_Owing ?? 0)}</td>
                            <td className="num-col">{fmtCur(grossRow)}</td>
                            <td className="num-col">{fmtCur(row.Discounts)}</td>
                            <td className="num-col">{fmtCur(netRec)}</td>
                            <td className="num-col text-success">{fmtCur(row.Payments)}</td>
                            <td className="num-col">
                              <div className="dash-coll-cell">
                                <div className="dash-bar-track dash-mini-track">
                                  <div
                                    className={`dash-bar-fill ${rateTone(rate)}`}
                                    style={{ width: `${Math.min(Math.max(rate, 0), 100)}%` }}
                                  />
                                </div>
                                <span className="dash-coll-pct">{rate}%</span>
                              </div>
                            </td>
                            <td
                              className={`num-col ${row.Net_Balance > 0 ? 'text-danger' : 'text-success'}`}
                              style={{ fontWeight: 600 }}
                            >
                              {fmtCur(row.Net_Balance)}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                    <tfoot>
                      <tr>
                        <td>Total</td>
                        <td className="num-col">{fmtNum(totals.Students)}</td>
                        <td className="num-col">{fmtNum(totals.Students_Owing)}</td>
                        <td className="num-col">{fmtCur(totals.Gross_Billed)}</td>
                        <td className="num-col">{fmtCur(totals.Discounts)}</td>
                        <td className="num-col">{fmtCur(totals.Net_Receivable)}</td>
                        <td className="num-col text-success">{fmtCur(totals.Payments)}</td>
                        <td className="num-col">{overallCollectionPct}%</td>
                        <td className="num-col">{fmtCur(totals.Net_Balance)}</td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
              </div>
            </>
          )}
        </div>
      ) : (
        <div className="empty-state card">
          <h3>Unable to load financial data</h3>
          <p>Check your connection to the backend server and refresh the page.</p>
        </div>
      )}
    </div>
  );
}
