import { useState, useEffect } from 'react';
import { PieChart as PieChartIcon, Activity, ChevronLeft, ChevronRight, X } from 'lucide-react';
import { PieChart, Pie, Cell, BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from 'recharts';
import { api } from '../../utils/api';
import { getApiErrorMessage } from '../../utils/apiError';
import { useDebouncedValue } from '../../utils/useDebouncedValue';

interface AuditLogItem {
  id: number;
  time: string;
  user: string;
  action: string;
  target: string;
  detail: string;
}

interface AuditFilters {
  username: string;
  action: string;
  start_date: string;
  end_date: string;
  search: string;
}

const COLORS = ['#c2410c', '#ea580c', '#eab308', '#60a5fa', '#a78bfa'];
const PAGE_SIZE = 50;
const NO_FILTERS: AuditFilters = { username: '', action: '', start_date: '', end_date: '', search: '' };

/** Admin → Audit Logs: filterable, paged audit trail with charts for the rows shown. */
export default function AuditTab() {
  const [logs, setLogs] = useState<AuditLogItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  const [filters, setFilters] = useState<AuditFilters>(NO_FILTERS);
  const [facets, setFacets] = useState<{ users: string[]; actions: string[] }>({ users: [], actions: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const debouncedSearch = useDebouncedValue(filters.search, 350);
  const debouncedStart = useDebouncedValue(filters.start_date, 350);
  const debouncedEnd = useDebouncedValue(filters.end_date, 350);

  useEffect(() => {
    let active = true;
    api.get<{ users?: string[]; actions?: string[] }>('/api/admin/audit-logs/facets')
      .then((res) => {
        if (active) setFacets({ users: res.data.users || [], actions: res.data.actions || [] });
      })
      .catch(() => { /* dropdowns stay empty; typing a search still works */ });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams({ skip: String(page * PAGE_SIZE), limit: String(PAGE_SIZE) });
    if (filters.username) params.set('username', filters.username);
    if (filters.action) params.set('action', filters.action);
    if (debouncedStart) params.set('start_date', debouncedStart);
    if (debouncedEnd) params.set('end_date', debouncedEnd);
    if (debouncedSearch.trim()) params.set('search', debouncedSearch.trim());
    const load = async () => {
      setLoading(true);
      try {
        const res = await api.get<{ items?: AuditLogItem[]; total?: number } | AuditLogItem[]>(`/api/admin/audit-logs?${params}`);
        if (!active) return;
        const items = Array.isArray(res.data) ? res.data : (res.data.items || []);
        setLogs(items);
        setTotal(Array.isArray(res.data) ? items.length : Number(res.data.total ?? items.length));
        setError('');
      } catch (e) {
        if (!active) return;
        setError(getApiErrorMessage(e, 'Failed to load audit logs.'));
      } finally {
        if (active) setLoading(false);
      }
    };
    void load();
    return () => { active = false; };
  }, [page, filters.username, filters.action, debouncedStart, debouncedEnd, debouncedSearch]);

  const setFilter = (key: keyof AuditFilters, value: string) => {
    setFilters((prev) => ({ ...prev, [key]: value }));
    setPage(0);
  };
  const hasFilters = Object.values(filters).some(Boolean);
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const firstRow = total === 0 ? 0 : page * PAGE_SIZE + 1;
  const lastRow = Math.min(total, (page + 1) * PAGE_SIZE);

  // Prepare chart data
  const actionCounts = logs.reduce<Record<string, number>>((acc, log) => {
    acc[log.action] = (acc[log.action] || 0) + 1;
    return acc;
  }, {});
  const actionChartData = Object.keys(actionCounts).map(k => ({ name: k, value: actionCounts[k] }));

  const userCounts = logs.reduce<Record<string, number>>((acc, log) => {
    acc[log.user] = (acc[log.user] || 0) + 1;
    return acc;
  }, {});
  const userChartData = Object.keys(userCounts).map(k => ({ name: k, count: userCounts[k] })).sort((a,b) => b.count - a.count).slice(0,10);

  return (
    <div className="stack-lg animate-fade-in">
      <div className="adm-audit-charts">
        <div className="card adm-chart-box">
          <div className="card-header" style={{ marginBottom: '12px' }}>
            <h4 className="card-title"><PieChartIcon size={16} className="text-primary" /> Logs by Action Type <span className="text-muted" style={{ fontWeight: 400, fontSize: '0.75rem' }}>(rows shown)</span></h4>
          </div>
          <div style={{ flex: 1, minHeight: 0 }}>
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie
                  data={actionChartData}
                  cx="50%"
                  cy="50%"
                  innerRadius={56}
                  outerRadius={92}
                  paddingAngle={4}
                  dataKey="value"
                >
                  {actionChartData.map((_, index) => (
                    <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                  ))}
                </Pie>
                <Tooltip contentStyle={{ backgroundColor: 'var(--bg-elevated)', borderColor: 'var(--border-color)', color: 'var(--text-primary)', borderRadius: '8px', boxShadow: 'var(--shadow-modal)' }} />
                <Legend verticalAlign="bottom" height={32} />
              </PieChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="card adm-chart-box">
          <div className="card-header" style={{ marginBottom: '12px' }}>
            <h4 className="card-title"><Activity size={16} className="text-primary" /> User Activity <span className="text-muted" style={{ fontWeight: 400, fontSize: '0.75rem' }}>(rows shown)</span></h4>
          </div>
          <div style={{ flex: 1, minHeight: 0 }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={userChartData} layout="vertical" margin={{ top: 5, right: 24, left: 16, bottom: 5 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" />
                <XAxis type="number" stroke="var(--text-secondary)" tick={{ fontSize: 12 }} />
                <YAxis dataKey="name" type="category" stroke="var(--text-secondary)" width={84} tick={{ fontSize: 12 }} />
                <Tooltip contentStyle={{ backgroundColor: 'var(--bg-elevated)', borderColor: 'var(--border-color)', color: 'var(--text-primary)', borderRadius: '8px', boxShadow: 'var(--shadow-modal)' }} />
                <Bar dataKey="count" fill="#c2410c" radius={[0, 4, 4, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      <div className="ledger-sheet">
        <div className="ledger-telemetry">
          <div className="telemetry-metrics">
            <div className="telemetry-metric">
              <span className="telemetry-label">Audit Ledger</span>
              <span className="telemetry-value">System Activity Trail</span>
            </div>
            <div className="telemetry-metric">
              <span className="telemetry-label">{hasFilters ? 'Matching Records' : 'Total Records'}</span>
              <span className="telemetry-value numeric">{total.toLocaleString()}</span>
            </div>
          </div>
        </div>
        <div className="adm-audit-filters" role="search" aria-label="Filter audit logs">
          <label>
            <span>User</span>
            <select value={filters.username} onChange={(e) => setFilter('username', e.target.value)}>
              <option value="">All users</option>
              {facets.users.map((u) => <option key={u} value={u}>{u}</option>)}
            </select>
          </label>
          <label>
            <span>Action</span>
            <select value={filters.action} onChange={(e) => setFilter('action', e.target.value)}>
              <option value="">All actions</option>
              {facets.actions.map((a) => <option key={a} value={a}>{a}</option>)}
            </select>
          </label>
          <label>
            <span>From</span>
            <input type="date" value={filters.start_date} max={filters.end_date || undefined} onChange={(e) => setFilter('start_date', e.target.value)} />
          </label>
          <label>
            <span>To</span>
            <input type="date" value={filters.end_date} min={filters.start_date || undefined} onChange={(e) => setFilter('end_date', e.target.value)} />
          </label>
          <label className="adm-audit-search">
            <span>Search target / detail</span>
            <input type="search" placeholder="Student ID, batch, reference…" value={filters.search} onChange={(e) => setFilter('search', e.target.value)} />
          </label>
          {hasFilters && (
            <button type="button" className="btn btn-outline btn-sm" onClick={() => { setFilters(NO_FILTERS); setPage(0); }}>
              <X size={13} /> Clear
            </button>
          )}
        </div>
        {error && <div className="alert alert-danger" role="alert" style={{ margin: '8px 12px' }}>{error}</div>}
        <div className="table-wrapper" style={{ maxHeight: '480px', overflowY: 'auto' }}>
          <table className="data-table">
            <thead>
              <tr>
                <th>Time</th>
                <th>User</th>
                <th>Action</th>
                <th>Target</th>
                <th>Detail</th>
              </tr>
            </thead>
            <tbody>
              {logs.map((l) => (
                <tr key={l.id}>
                  <td className="numeric" style={{ whiteSpace: 'nowrap' }}>{new Date(l.time).toLocaleString()}</td>
                  <td>{l.user}</td>
                  <td><span className="badge badge-neutral">{l.action}</span></td>
                  <td>{l.target}</td>
                  <td>{l.detail}</td>
                </tr>
              ))}
              {logs.length === 0 && (
                <tr>
                  <td colSpan={5} style={{ textAlign: 'center', padding: '24px' }} className="text-muted">
                    {loading ? 'Loading audit logs…' : hasFilters ? 'No audit logs match these filters.' : 'No audit logs found.'}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        <div className="adm-audit-pager">
          <span className="text-muted">
            {total === 0 ? 'No records' : `Showing ${firstRow.toLocaleString()}–${lastRow.toLocaleString()} of ${total.toLocaleString()}`}
            {loading && logs.length > 0 ? ' · updating…' : ''}
          </span>
          <div className="adm-audit-pager-buttons">
            <button type="button" className="btn btn-outline btn-sm" disabled={page === 0 || loading} onClick={() => setPage((p) => Math.max(0, p - 1))} aria-label="Previous page">
              <ChevronLeft size={14} /> Prev
            </button>
            <span className="numeric">Page {page + 1} of {pageCount}</span>
            <button type="button" className="btn btn-outline btn-sm" disabled={page + 1 >= pageCount || loading} onClick={() => setPage((p) => p + 1)} aria-label="Next page">
              Next <ChevronRight size={14} />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
