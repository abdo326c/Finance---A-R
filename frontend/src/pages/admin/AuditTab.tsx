import { useState, useEffect, useCallback } from 'react';
import { PieChart as PieChartIcon, Activity } from 'lucide-react';
import { PieChart, Pie, Cell, BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from 'recharts';
import { api } from '../../utils/api';

interface AuditLogItem {
  id: number;
  time: string;
  user: string;
  action: string;
  target: string;
  detail: string;
}

const COLORS = ['#c2410c', '#ea580c', '#eab308', '#60a5fa', '#a78bfa'];

/** Admin → Audit Logs: charts and the latest audit trail. */
export default function AuditTab() {
  const [logs, setLogs] = useState<AuditLogItem[]>([]);

  const fetchLogs = useCallback(async () => {
    try {
      const res = await api.get<{ items?: AuditLogItem[] } | AuditLogItem[]>('/api/admin/audit-logs');
      const items = Array.isArray(res.data) ? res.data : (res.data.items || []);
      setLogs(items);
    } catch (e) {
      console.error(e);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const load = async () => {
      if (!active) return;
      await fetchLogs();
    };
    void load();
    return () => { active = false; };
  }, [fetchLogs]);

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
            <h4 className="card-title"><PieChartIcon size={16} className="text-primary" /> Logs Count by Action Type</h4>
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
            <h4 className="card-title"><Activity size={16} className="text-primary" /> User Activity Volume</h4>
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
              <span className="telemetry-label">Records Shown</span>
              <span className="telemetry-value numeric">{logs.length}</span>
            </div>
          </div>
        </div>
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
              {logs.length === 0 && <tr><td colSpan={5} style={{ textAlign: 'center', padding: '24px' }} className="text-muted">No audit logs found.</td></tr>}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
