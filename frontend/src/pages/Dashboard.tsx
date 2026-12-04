import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Award,
  BarChart3,
  Building2,
  Calculator,
  FileSpreadsheet,
  PieChart as PieChartIcon,
  Receipt,
  RotateCcw,
  Scale,
  UserPlus,
  Wallet,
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
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import { isEditorOrAdmin } from '../utils/auth';

interface DashboardData {
  metrics: {
    gross_billed: number;
    total_discounts: number;
    total_payments: number;
    net_balance: number;
    net_adjustments: number;
    total_students: number;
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

  useEffect(() => {
    let active = true;
    const loadMetrics = async () => {
      setLoading(true);
      try {
        const response = await api.get<DashboardData>('/api/dashboard/metrics', {
          params: { term, year, college },
        });
        if (active) setData(response.data);
      } catch (error: unknown) {
        console.error('Error fetching dashboard data', error);
        toast.error(getApiErrorMessage(error, 'Failed to load dashboard metrics.'));
      } finally {
        if (active) setLoading(false);
      }
    };
    void loadMetrics();
    return () => {
      active = false;
    };
  }, [term, year, college, toast]);

  const formatNumber = (value: number) =>
    new Intl.NumberFormat('en-EG', { maximumFractionDigits: 0 }).format(value || 0);

  const formatCurrency = (value: number) => `EGP ${formatNumber(value)}`;

  const PIE_COLORS = ['#16325b', '#2b5c8f', '#157347', '#b4822c', '#64748b'];
  const hasFilters = term !== 'All Terms' || year !== 'All Years' || college !== 'All Colleges';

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
      <div className="page-header">
        <div>
          <h1>Financial Overview</h1>
          <p>University accounts receivable, scholarship impact, and tuition collections across cohorts.</p>
        </div>

        {canWrite && (
          <div className="dash-quick-actions">
            <Link to="/operations" className="btn-primary">
              <Calculator size={15} />
              Post Transaction
            </Link>
            <Link to="/registration" className="btn-secondary">
              <UserPlus size={15} />
              Registration
            </Link>
            <Link to="/bulk" className="btn-secondary">
              <FileSpreadsheet size={15} />
              Bulk Upload
            </Link>
          </div>
        )}
      </div>

      <div className="dash-filters-bar standard-card">
        <div className="dash-filter-group">
          <label className="form-label" htmlFor="dash-term">Term</label>
          <select id="dash-term" value={term} onChange={(e) => setTerm(e.target.value)}>
            <option value="All Terms">All Terms</option>
            {lookups.terms.map((t: string) => (
              <option key={t} value={t}>{t}</option>
            ))}
          </select>
        </div>

        <div className="dash-filter-group">
          <label className="form-label" htmlFor="dash-year">Academic Year</label>
          <select id="dash-year" value={year} onChange={(e) => setYear(e.target.value)}>
            <option value="All Years">All Years</option>
            {lookups.years.map((y: number) => (
              <option key={y} value={y}>{y}</option>
            ))}
          </select>
        </div>

        <div className="dash-filter-group">
          <label className="form-label" htmlFor="dash-college">College</label>
          <select id="dash-college" value={college} onChange={(e) => setCollege(e.target.value)}>
            <option value="All Colleges">All Colleges</option>
            {lookups.colleges.map((c: string) => (
              <option key={c} value={c}>{c}</option>
            ))}
          </select>
        </div>

        {hasFilters && (
          <div className="dash-filter-reset">
            <button
              type="button"
              className="btn-ghost"
              onClick={() => {
                setTerm('All Terms');
                setYear('All Years');
                setCollege('All Colleges');
              }}
            >
              <RotateCcw size={14} />
              Reset
            </button>
          </div>
        )}
      </div>

      {loading ? (
        <div className="dash-loading standard-card">
          <div className="spinner-large" />
          <p>Loading financial ledger metrics...</p>
        </div>
      ) : data ? (
        <>
          <div className="kpi-grid">
            <div className="kpi-card standard-card">
              <div className="kpi-top">
                <span className="kpi-label">Gross Billed</span>
                <span className="kpi-icon-badge kpi-icon-navy">
                  <Receipt size={16} />
                </span>
              </div>
              <div className="kpi-amount tabular-nums">
                <span className="kpi-currency">EGP</span>
                <span>{formatNumber(data.metrics.gross_billed)}</span>
              </div>
              <div className="kpi-sub">
                {data.metrics.total_students.toLocaleString()} students ({data.metrics.active_count.toLocaleString()} active)
              </div>
            </div>

            <div className="kpi-card standard-card">
              <div className="kpi-top">
                <span className="kpi-label">Total Scholarships</span>
                <span className="kpi-icon-badge kpi-icon-amber">
                  <Award size={16} />
                </span>
              </div>
              <div className="kpi-amount tabular-nums">
                <span className="kpi-currency">EGP</span>
                <span>{formatNumber(data.metrics.total_discounts)}</span>
              </div>
              <div className="kpi-sub">
                {discountPct}% of gross tuition billed
              </div>
            </div>

            <div className="kpi-card standard-card">
              <div className="kpi-top">
                <span className="kpi-label">Total Payments</span>
                <span className="kpi-icon-badge kpi-icon-green">
                  <Wallet size={16} />
                </span>
              </div>
              <div className="kpi-amount tabular-nums">
                <span className="kpi-currency">EGP</span>
                <span>{formatNumber(data.metrics.total_payments)}</span>
              </div>
              <div className="kpi-sub">
                {collectionPct}% collected of net receivables
              </div>
            </div>

            <div className="kpi-card standard-card">
              <div className="kpi-top">
                <span className="kpi-label">Net Balance Due</span>
                <span className="kpi-icon-badge kpi-icon-slate">
                  <Scale size={16} />
                </span>
              </div>
              <div className="kpi-amount tabular-nums">
                <span className="kpi-currency">EGP</span>
                <span>{formatNumber(data.metrics.net_balance)}</span>
              </div>
              <div className="kpi-sub">
                {data.metrics.net_balance > 0 ? 'Outstanding student receivable' : 'No open receivable balance'}
              </div>
            </div>
          </div>

          {breakdown.length === 0 ? (
            <div className="empty-state dash-empty-state">
              <div className="empty-state-icon">
                <BarChart3 size={22} />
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
              <div className="charts-grid">
                <div className="chart-card standard-card">
                  <div className="chart-header">
                    <BarChart3 size={17} className="chart-header-icon" />
                    <h3 className="chart-title">Revenue Breakdown by College</h3>
                  </div>
                  <div style={{ width: '100%', height: 320 }}>
                    <ResponsiveContainer>
                      <BarChart data={breakdown} margin={{ top: 12, right: 16, left: 8, bottom: 4 }}>
                        <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" vertical={false} />
                        <XAxis dataKey="College" stroke="var(--text-secondary)" tick={{ fontSize: 12 }} />
                        <YAxis
                          stroke="var(--text-secondary)"
                          tick={{ fontSize: 12 }}
                          tickFormatter={(v) => `${(v / 1000000).toFixed(1)}M`}
                        />
                        <RechartsTooltip
                          formatter={(value) => formatCurrency(Number(value ?? 0))}
                          contentStyle={{
                            backgroundColor: 'var(--surface-color)',
                            borderColor: 'var(--border-strong)',
                            borderRadius: '8px',
                            boxShadow: 'var(--shadow-md)',
                          }}
                        />
                        <Legend wrapperStyle={{ paddingTop: '14px', fontSize: '12px' }} />
                        <Bar dataKey="Tuition_Billed" name="Gross Tuition" fill="#16325b" radius={[4, 4, 0, 0]} />
                        <Bar dataKey="Discounts" name="Scholarships" fill="#b42318" radius={[4, 4, 0, 0]} />
                        <Bar dataKey="Payments" name="Collected" fill="#157347" radius={[4, 4, 0, 0]} />
                      </BarChart>
                    </ResponsiveContainer>
                  </div>
                </div>

                <div className="chart-card standard-card">
                  <div className="chart-header">
                    <PieChartIcon size={17} className="chart-header-icon" />
                    <h3 className="chart-title">Students by College</h3>
                  </div>
                  <div style={{ width: '100%', height: 320 }}>
                    <ResponsiveContainer>
                      <PieChart>
                        <Pie
                          data={breakdown}
                          cx="50%"
                          cy="46%"
                          innerRadius={66}
                          outerRadius={104}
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
                            backgroundColor: 'var(--surface-color)',
                            borderColor: 'var(--border-strong)',
                            borderRadius: '8px',
                          }}
                        />
                        <Legend wrapperStyle={{ fontSize: '12px' }} />
                      </PieChart>
                    </ResponsiveContainer>
                  </div>
                </div>
              </div>

              <div className="standard-card dash-table-card">
                <div className="chart-header" style={{ marginBottom: '16px' }}>
                  <Building2 size={17} className="chart-header-icon" />
                  <h3 className="chart-title">Detailed Revenue Breakdown</h3>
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
