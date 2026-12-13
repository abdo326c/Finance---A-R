import { useState } from 'react';
import { Download, RefreshCw, ShieldCheck, Users } from 'lucide-react';
import { api } from '../../utils/api';
import { useToast } from '../../context/useToast';
import { getApiErrorMessage } from '../../utils/apiError';

type Workspace = 'all' | 'pg' | 'ug';

interface SyncRow {
  workspace: string;
  student_id: number;
  kind: string;
  field: string;
  ar_value: string;
  master_value: string;
  action: string;
}

interface SummaryItem {
  workspace: string;
  kind: string;
  label: string;
  rows: number;
  students: number;
}

interface CheckResult {
  checked_at: string;
  total_rows: number;
  total_students: number;
  summary: SummaryItem[];
  rows: SyncRow[];
  truncated: boolean;
}

/**
 * Admin → Student Data Sync. Student Payments' student_master is the one source of
 * student identity; this lists where A/R still disagrees with it and fixes the safe
 * cases. It runs on the server, so no database tokens are needed on anyone's computer.
 */
export default function StudentSyncTab() {
  const { toast, confirm } = useToast();
  const [workspace, setWorkspace] = useState<Workspace>('all');
  const [result, setResult] = useState<CheckResult | null>(null);
  const [busy, setBusy] = useState<'' | 'check' | 'download' | 'apply'>('');

  const runCheck = async () => {
    setBusy('check');
    try {
      const res = await api.get<CheckResult>('/api/admin/student-sync/check', { params: { workspace } });
      setResult(res.data);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Check failed'));
    } finally {
      setBusy('');
    }
  };

  const download = async () => {
    setBusy('download');
    try {
      const res = await api.get('/api/admin/student-sync/review.xlsx', { params: { workspace }, responseType: 'blob' });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `student_master_sync_${workspace}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Download failed'));
    } finally {
      setBusy('');
    }
  };

  const fixable = (result?.summary || []).filter((s) => s.kind !== 'bare_tag').reduce((n, s) => n + s.rows, 0);

  const apply = async () => {
    const ok = await confirm({
      title: 'Apply student data sync?',
      message:
        'A/R levels will follow the (PG)/(UG) tag in Student Payments, empty Student Payments fields will be filled from A/R, ' +
        'missing students will be added to Student Payments, and old A/R copies of identity fields will be cleared. ' +
        'Programs that are only "(PG)" or "(UG)" are left for you to fix. Every run is recorded in the audit log.',
      confirmLabel: 'Apply changes',
      variant: 'danger',
    });
    if (!ok) return;
    setBusy('apply');
    try {
      const res = await api.post('/api/admin/student-sync/apply', { workspace, confirm: true });
      const left = Number(res.data?.remaining_rows || 0);
      toast.success(left ? `Applied. ${left} item(s) still need a manual fix.` : 'Applied. A/R and Student Payments now agree.');
      await runCheck();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Apply failed'));
    } finally {
      setBusy('');
    }
  };

  return (
    <div className="stack-md animate-fade-in">
      <div className="card stack-sm">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Users size={17} className="text-primary" /> Student Data Sync</h3>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <select
              className="form-control"
              style={{ width: "auto" }}
              aria-label="Module"
              value={workspace}
              onChange={(e) => { setWorkspace(e.target.value as Workspace); setResult(null); }}
              disabled={busy !== ''}
            >
              <option value="all">PG and UG</option>
              <option value="pg">PG only</option>
              <option value="ug">UG only</option>
            </select>
            <button type="button" className="btn-secondary btn-sm" onClick={() => void runCheck()} disabled={busy !== ''}>
              <RefreshCw size={14} /> {busy === 'check' ? 'Checking…' : 'Check'}
            </button>
            <button type="button" className="btn-secondary btn-sm" onClick={() => void download()} disabled={busy !== '' || !result || result.total_rows === 0}>
              <Download size={14} /> {busy === 'download' ? 'Preparing…' : 'Download review file'}
            </button>
            <button type="button" className="btn-primary btn-sm" onClick={() => void apply()} disabled={busy !== '' || !result || fixable === 0}>
              <ShieldCheck size={14} /> {busy === 'apply' ? 'Applying…' : 'Apply'}
            </button>
          </div>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Student names, IDs, contacts, college, program and the (PG)/(UG) level come from Student Payments. Check lists where
          A/R still disagrees and changes nothing. Apply fixes the safe cases after you confirm.
        </p>
      </div>

      {result && (
        <div className="card stack-sm">
          {result.total_rows === 0 ? (
            <p style={{ margin: 0 }}>A/R and Student Payments agree. Nothing to do.</p>
          ) : (
            <>
              <p style={{ margin: 0 }}>
                <strong>{result.total_rows}</strong> difference(s) for <strong>{result.total_students}</strong> student(s).
                <span className="text-muted"> Checked {new Date(result.checked_at).toLocaleString()}.</span>
              </p>
              <div className="table-wrapper">
                <table className="data-table">
                  <thead>
                    <tr><th>Module</th><th>What</th><th className="numeric">Students</th><th className="numeric">Items</th></tr>
                  </thead>
                  <tbody>
                    {result.summary.map((s) => (
                      <tr key={`${s.workspace}-${s.kind}`}>
                        <td>{s.workspace.toUpperCase()}</td>
                        <td>{s.label}</td>
                        <td className="numeric">{s.students}</td>
                        <td className="numeric">{s.rows}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="table-wrapper" style={{ maxHeight: 420, overflowY: 'auto' }}>
                <table className="data-table">
                  <thead>
                    <tr><th>Module</th><th>Student ID</th><th>Field</th><th>A/R</th><th>Student Payments</th><th>Action</th></tr>
                  </thead>
                  <tbody>
                    {result.rows.map((r, i) => (
                      <tr key={`${r.workspace}-${r.student_id}-${r.kind}-${r.field}-${i}`}>
                        <td>{r.workspace.toUpperCase()}</td>
                        <td className="numeric">{r.student_id}</td>
                        <td>{r.field || '—'}</td>
                        <td>{r.ar_value || '—'}</td>
                        <td>{r.master_value || '—'}</td>
                        <td>{r.action}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {result.truncated && (
                <p className="text-muted" style={{ margin: 0, fontSize: '0.8125rem' }}>
                  Showing the first {result.rows.length}. Download the review file for all of them.
                </p>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
