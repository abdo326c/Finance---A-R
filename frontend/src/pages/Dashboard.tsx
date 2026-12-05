import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import axios from 'axios';
import {
  BarChart3,
  Building2,
  Calculator,
  FileSpreadsheet,
  Landmark,
  PieChart as PieChartIcon,
  RotateCcw,
  UserPlus,
} from 'lucide-react';
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip as RechartsTooltip,
  Legend,
  ResponsiveContainer,
  PieChart,
  Pie,
  Cell,
} from 'recharts';
import './Dashboard.css';
import { cachedGet } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import { isEditorOrAdmin } from '../utils/auth';
import PageHeader from '../components/PageHeader';

interface DashboardData {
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
  breakdown: Array<{
    College: string;
    Students: number;
    Tuition_Billed: number;
    Discounts: number;
    Payments: number;
    Net_Balance: number;
  }>;
}

export default function Dashboard() {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const [data, setData] = useState<DashboardData | null>(null);
  const [loading, setLoading] = useState(true);
  const canWrite = isEditorOrAdmin();

  const [term, setTerm] = useState('All Terms');
  const [year, setYear] = useState('All Years');
  const [college, setCollege] = useState('All Colleges');
  const [level, setLevel] = useState('All Levels');

  useEffect(() => {
    const controller = new AbortController();
    const loadMetrics = async () => {
      setLoading(true);
      try {
        const result = await cachedGet<DashboardData>(
          '/api/dashboard/metrics',
          { params: { term, year, college, level }, signal: controller.signal },
          30_000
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

  const formatNumber = (value: number) =>
    new Intl.NumberFormat('en-EG', { maximumFractionDigits: 0 }).format(value || 0);

  const formatCurrency = (value: number) => `EGP ${formatNumber(value)}`;

  const PIE_COLORS = ['#c2410c', '#ea580c', '#eab308', '#60a5fa', '#a78bfa'];
  const hasFilters = term !== 'All Terms' || year !== 'All Years' || college !== 'All Colleges' || level !== 'All Levels';

  const breakdown = data?.breakdown ?? [];
  const totals = breakdown.reduce(
    (acc, row) => ({
      Students: acc.Students + (row.Students || 0),
      Tuition_Billed: acc.Tuition_Billed + (row.Tuition_Billed || 0),
      Discounts: acc.Discounts + (row.Discounts || 0),
      Payments: acc.Payments + (row.Payments || 0),
      Net_Balance: acc.Net_Balance + (row.Net_Balance || 0),
    }),
    { Students: 0, Tuition_Billed: 0, Discounts: 0, Payments: 0, Net_Balance: 0 }
  );

  const gross = data?.metrics.gross_billed || 0;
  const collected = data?.metrics.total_payments || 0;
  const discounts = data?.metrics.total_discounts || 0;
  const openDue = Math.max(data?.metrics.net_balance || 0, 0);
  const splitDenom = Math.max(collected + discounts + openDue, gross, 1);
  const collectedShare = Math.round((collected / splitDenom) * 100);
  const discountShare = Math.round((discounts / splitDenom) * 100);
  const dueShare = Math.max(0, 100 - collectedShare - discountShare);

  const netExpected = data
    ? Math.max(data.metrics.gross_billed - data.metrics.total_discounts, 0)
    : 0;
  const collectionPct = netExpected > 0 && data
    ? Math.round((data.metrics.total_payments / netExpected) * 100)
    : 0;
  const discountPct = data && data.metrics.gross_billed > 0
    ? ((data.metrics.total_discounts / data.metrics.gross_billed) * 100).toFixed(1)
    : '0.0';

  return (
    <div className="page-container">
      <PageHeader
        title="Executive Overview"
        subtitle="University accounts receivable, scholarship impact, and tuition collections across cohorts."
        actions={
          canWrite ? (
            <>
              <Link to="/operations" className="btn-primary">
                <Calculator size={15} />
                Post Transaction
              </Link>
              <Link to="/registration" className="btn-secondary">
                <UserPlus size={15} />
                Registration
              </Link>
              <Link to="/bulk" className="btn-teal-soft">
                <FileSpreadsheet size={15} />
                Bulk Upload
              </Link>
            </>
          ) : undefined
        }
      />

      <div className="card" style={{ marginBottom: '1rem', padding: '0.85rem 1.15rem' }}>
        <div className="filter-bar">
          <div className="form-group">
            <label htmlFor="dash-term">Term</label>
            <select id="dash-term" value={term} onChange={(e) => setTerm(e.target.value)}>
              <option value="All Terms">All Terms</option>
              {lookups.terms.map((t: string) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>
          </div>

          <div className="form-group">
            <label htmlFor="dash-year">Academic Year</label>
            <select id="dash-year" value={year} onChange={(e) => setYear(e.target.value)}>
              <option value="All Years">All Years</option>
              {lookups.years.map((y: number) => (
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
                <option key={l} value={l}>{l === 'PG' ? 'PG (Postgraduate)' : l === 'UG' ? 'UG (Undergraduate)' : l}</option>
              ))}
            </select>
          </div>

          {hasFilters && (
            <button
              type="button"
              className="btn-ghost"
              onClick={() => {
                setTerm('All Terms');
                setYear('All Years');
                setCollege('All Colleges');
                setLevel('All Levels');
              }}
            >
              <RotateCcw size={14} />
              Reset
            </button>
          )}
        </div>
      </div>

      {loading ? (
        <div className="dash-loading card">
          <div className="spinner-large" />
          <p>Loading financial ledger metrics...</p>
        </div>
      ) : data ? (
        <>
          {/* 60/40 Bento Hero Architecture matching Fawry Query */}
          <div className="dash-bento-hero">
            <div className="hero-treasury-card">
              <div className="hero-metric-top">
                <div>
                  <span className="hero-eyebrow">
                    <Landmark size={13} /> Gross Tuition Billed
                  </span>
                  <div className="hero-currency-value">
                    {formatCurrency(data.metrics.gross_billed)}
                  </div>
                </div>

                <Link to="/explorer" className="hero-tx-pill" title="Open Student Explorer">
                  <span className="hero-tx-pill-label">Total Students</span>
                  <span className="hero-tx-pill-val">{data.metrics.total_students.toLocaleString()}</span>
                </Link>
              </div>

              <div className="hero-split-box">
                <div className="split-track" role="img" aria-label="Receivables allocation breakdown">
                  <div className="split-seg-collected" style={{ width: `${collectedShare}%` }} />
                  <div className="split-seg-discount" style={{ width: `${discountShare}%` }} />
                  <div className="split-seg-due" style={{ width: `${dueShare}%` }} />
                </div>
                <div className="split-legend">
                  <span className="split-legend-item">
                    <span className="kpi-dot is-primary" /> Collected ({collectedShare}%)
                  </span>
                  <span className="split-legend-item">
                    <span className="kpi-dot is-warning" /> Scholarships ({discountShare}%)
                  </span>
                  <span className="split-legend-item">
                    <span className="kpi-dot is-info" /> Open Receivable ({dueShare}%)
                  </span>
                </div>
              </div>
            </div>

            <div className="health-quadrant-grid">
              <div className="stat-card">
                <div className="kpi-top">
                  <span className="kpi-label-row">
                    <span className={`kpi-dot ${data.metrics.net_balance > 0 ? 'is-danger' : 'is-success'}`} />
                    <span className="kpi-label">Net Balance Due</span>
                  </span>
                </div>
                <div className={`kpi-value ${data.metrics.net_balance > 0 ? 'text-danger' : 'text-success'}`}>
                  {formatCurrency(data.metrics.net_balance)}
                </div>
                <div className="kpi-sub">
                  {data.metrics.net_balance > 0 ? 'Outstanding receivable' : 'No open balance'}
                </div>
              </div>

              <div className="stat-card">
                <div className="kpi-top">
                  <span className="kpi-label-row">
                    <span className="kpi-dot is-success" />
                    <span className="kpi-label">Total Collected</span>
                  </span>
                </div>
                <div className="kpi-value">{formatCurrency(data.metrics.total_payments)}</div>
                <div className="kpi-sub">{collectionPct}% of net receivable</div>
              </div>

              <div className="stat-card">
                <div className="kpi-top">
                  <span className="kpi-label-row">
                    <span className="kpi-dot is-warning" />
                    <span className="kpi-label">Total Scholarships</span>
                  </span>
                </div>
                <div className="kpi-value">{formatCurrency(data.metrics.total_discounts)}</div>
                <div className="kpi-sub">{discountPct}% of gross billed</div>
              </div>

              <div className="stat-card">
                <div className="kpi-top">
                  <span className="kpi-label-row">
                    <span className="kpi-dot is-primary" />
                    <span className="kpi-label">Active Cohort Rate</span>
                  </span>
                </div>
                <div className="kpi-value">
                  {data.metrics.active_count.toLocaleString()}
                </div>
                <div className="kpi-sub">
                  {data.metrics.ug_count !== undefined && data.metrics.pg_count !== undefined
                    ? `UG: ${data.metrics.ug_count.toLocaleString()} · PG: ${data.metrics.pg_count.toLocaleString()}`
                    : `of ${data.metrics.total_students.toLocaleString()} enrolled students`}
                </div>
              </div>
            </div>
          </div>

          {breakdown.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-icon">
                <BarChart3 size={20} />
              </div>
              <h3>No Financial Activity Recorded Yet</h3>
              <p>
                {hasFilters
                  ? 'No transactions match the selected term, academic year, or college filter.'
                  : 'Your ledger is ready. Upload a registration cohort or import historical balances to populate college analytics.'}
              </p>
              <div className="empty-state-actions">
                {hasFilters && (
                  <button
                    type="button"
                    className="btn-secondary"
                    onClick={() => {
                      setTerm('All Terms');
                      setYear('All Years');
                      setCollege('All Colleges');
                      setLevel('All Levels');
                    }}
                  >
                    Clear Filters
                  </button>
                )}
                {canWrite && (
                  <>
                    <Link to="/registration" className="btn-primary">
                      <UserPlus size={15} />
                      Upload Registration Excel
                    </Link>
                    <Link to="/bulk" className="btn-secondary">
                      <FileSpreadsheet size={15} />
                      Run Bulk Import
                    </Link>
                  </>
                )}
              </div>
            </div>
          ) : (
            <>
              <div className="dash-charts-grid">
                <div className="card">
                  <div className="card-header">
                    <h2 className="card-title"><BarChart3 size={16} /> Revenue Breakdown by College</h2>
                  </div>
                  <div style={{ width: '100%', height: 300 }}>
                    <ResponsiveContainer>
                      <BarChart data={breakdown} margin={{ top: 10, right: 16, left: 8, bottom: 4 }}>
                        <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" vertical={false} />
                        <XAxis dataKey="College" stroke="var(--text-muted)" tick={{ fontSize: 12 }} />
                        <YAxis
                          stroke="var(--text-muted)"
                          tick={{ fontSize: 12 }}
                          tickFormatter={(v) => `${(v / 1000000).toFixed(1)}M`}
                        />
                        <RechartsTooltip
                          formatter={(value) => formatCurrency(Number(value ?? 0))}
                          contentStyle={{
                            backgroundColor: 'var(--bg-elevated)',
                            borderColor: 'var(--border-strong)',
                            borderRadius: '10px',
                            boxShadow: 'var(--shadow-modal)',
                          }}
                        />
                        <Legend wrapperStyle={{ paddingTop: '12px', fontSize: '12px' }} />
                        <Bar dataKey="Tuition_Billed" name="Gross Tuition" fill="#c2410c" radius={[4, 4, 0, 0]} />
                        <Bar dataKey="Discounts" name="Scholarships" fill="#eab308" radius={[4, 4, 0, 0]} />
                        <Bar dataKey="Payments" name="Collected" fill="#22c55e" radius={[4, 4, 0, 0]} />
                      </BarChart>
                    </ResponsiveContainer>
                  </div>
                </div>

                <div className="card">
                  <div className="card-header">
                    <h2 className="card-title"><PieChartIcon size={16} /> Students by College</h2>
                  </div>
                  <div style={{ width: '100%', height: 300 }}>
                    <ResponsiveContainer>
                      <PieChart>
                        <Pie
                          data={breakdown}
                          cx="50%"
                          cy="46%"
                          innerRadius={62}
                          outerRadius={98}
                          paddingAngle={3}
                          dataKey="Students"
                          nameKey="College"
                          label
                        >
                          {breakdown.map((_, index) => (
                            <Cell key={`cell-${index}`} fill={PIE_COLORS[index % PIE_COLORS.length]} />
                          ))}
                        </Pie>
                        <RechartsTooltip
                          contentStyle={{
                            backgroundColor: 'var(--bg-elevated)',
                            borderColor: 'var(--border-strong)',
                            borderRadius: '10px',
                          }}
                        />
                        <Legend wrapperStyle={{ fontSize: '12px' }} />
                      </PieChart>
                    </ResponsiveContainer>
                  </div>
                </div>
              </div>

              <div className="ledger-sheet">
                <div className="ledger-telemetry">
                  <span className="card-title"><Building2 size={15} /> Detailed Revenue Breakdown</span>
                  <div className="telemetry-group">
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Colleges:</span>
                      <span className="telemetry-value">{breakdown.length}</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Net Billed:</span>
                      <span className="telemetry-value">{formatCurrency(totals.Tuition_Billed - totals.Discounts)}</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Net Due:</span>
                      <span className={`telemetry-value ${totals.Net_Balance > 0 ? 'text-danger' : 'text-success'}`}>
                        {formatCurrency(totals.Net_Balance)}
                      </span>
                    </div>
                  </div>
                </div>
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>College</th>
                        <th className="num-col">Students</th>
                        <th className="num-col">Tuition Billed</th>
                        <th className="num-col">Discounts</th>
                        <th className="num-col">Payments</th>
                        <th className="num-col">Net Balance</th>
                      </tr>
                    </thead>
                    <tbody>
                      {breakdown.map((row) => (
                        <tr key={row.College}>
                          <td style={{ fontWeight: 600 }}>{row.College}</td>
                          <td className="num-col">{formatNumber(row.Students)}</td>
                          <td className="num-col">{formatCurrency(row.Tuition_Billed)}</td>
                          <td className="num-col">{formatCurrency(row.Discounts)}</td>
                          <td className="num-col text-success">{formatCurrency(row.Payments)}</td>
                          <td
                            className={`num-col ${
                              row.Net_Balance > 0 ? 'text-danger' : 'text-success'
                            }`}
                            style={{ fontWeight: 600 }}
                          >
                            {formatCurrency(row.Net_Balance)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                    <tfoot>
                      <tr>
                        <td>Total</td>
                        <td className="num-col">{formatNumber(totals.Students)}</td>
                        <td className="num-col">{formatCurrency(totals.Tuition_Billed)}</td>
                        <td className="num-col">{formatCurrency(totals.Discounts)}</td>
                        <td className="num-col text-success">{formatCurrency(totals.Payments)}</td>
                        <td className="num-col">{formatCurrency(totals.Net_Balance)}</td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
              </div>
            </>
          )}
        </>
      ) : (
        <div className="empty-state">
          <h3>Unable to load financial data</h3>
          <p>Check your connection to the backend server and refresh the page.</p>
        </div>
      )}
    </div>
  );
}
