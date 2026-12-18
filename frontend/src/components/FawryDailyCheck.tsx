import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, CalendarCheck, CheckCircle, Clock, RefreshCw, XCircle } from 'lucide-react';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';

export interface FawryCheckDay {
  date: string;
  fawry_count: number;
  fawry_amount: number;
  posted_count: number;
  posted_amount: number;
  unposted_count: number;
  unposted_amount: number;
}

export interface BmCheckDay {
  date: string;
  deposit_count: number;
  deposit_amount: number;
  posted_count: number;
  posted_amount: number;
  unposted_count: number;
  unposted_amount: number;
}

/** Banque Misr USD deposits matched to a student vs the ones posted in A/R. */
export interface BmCheckResult {
  currency: string;
  deposit_count: number;
  deposit_amount: number;
  unposted_count: number;
  unposted_amount: number;
  unposted_days: BmCheckDay[];
  unmatched_count: number;
  unmatched_amount: number;
}

export interface FawryDailyCheckResult {
  ok: boolean;
  mapping: string;
  start_date: string;
  end_date: string;
  grace_days: number;
  fawry_count: number;
  fawry_amount: number;
  unposted_count: number;
  unposted_amount: number;
  unposted_days: FawryCheckDay[];
  no_student_id_count: number;
  vanished_count: number;
  links_checked: number;
  bm?: BmCheckResult;
}

/** Stored summary of a past run (GET /api/reconciliation/daily-check/last). */
export interface LastDailyCheckRun {
  run_at: string;
  source: 'scheduled' | 'manual';
  user?: string | null;
  ok: boolean;
  error?: string;
  start_date?: string;
  end_date?: string;
  unposted_count?: number;
  unposted_amount?: number;
  unposted_day_count?: number;
  bm_unposted_count?: number;
  vanished_count?: number;
  workspace_errors?: number;
}

function describeRun(run: LastDailyCheckRun): string {
  if (run.error) return 'Could not run: the Student Payments Database was unavailable.';
  if (run.ok) return 'All Fawry and BM payments in the window are posted.';
  const parts: string[] = [];
  const fawry = run.unposted_count || 0;
  const bm = run.bm_unposted_count || 0;
  if (fawry || bm) parts.push(`${fawry} Fawry and ${bm} BM payment(s) not posted`);
  if (run.vanished_count) parts.push(`${run.vanished_count} linked payment(s) no longer valid`);
  if (run.workspace_errors) parts.push('a workspace could not be read');
  return (parts.join('; ') || 'Needs attention') + '.';
}

const when = (iso: string) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
};

const money = (n: number) => n.toLocaleString('en-EG', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/**
 * Per payment day: settled Fawry Tuition payments, and BM USD deposits, vs the ones posted in A/R.
 * The same check runs every morning from GitHub and fails when they disagree.
 */
export default function FawryDailyCheck() {
  const { toast } = useToast();
  const [loading, setLoading] = useState(false);
  const [days, setDays] = useState(30);
  const [result, setResult] = useState<FawryDailyCheckResult | null>(null);
  const [lastScheduled, setLastScheduled] = useState<LastDailyCheckRun | null>(null);

  useEffect(() => {
    let active = true;
    api.get<{ scheduled?: LastDailyCheckRun | null }>('/api/reconciliation/daily-check/last')
      .then((res) => {
        if (active) setLastScheduled(res?.data?.scheduled ?? null);
      })
      .catch(() => { /* older servers have no stored runs; "Check now" still works */ });
    return () => { active = false; };
  }, []);

  const check = async () => {
    setLoading(true);
    try {
      const res = await api.get<FawryDailyCheckResult>('/api/reconciliation/daily-check', { params: { days } });
      setResult(res.data);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Could not compare Fawry with A/R.'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="card stack-md">
      <div className="card-header" style={{ marginBottom: 0 }}>
        <h3 className="card-title"><CalendarCheck size={16} /> Fawry &amp; BM vs A/R by payment day</h3>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <label className="text-muted" style={{ fontSize: '0.85rem', display: 'flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap', margin: 0 }}>
            Last
            <select
              value={days}
              onChange={e => setDays(Number(e.target.value))}
              aria-label="Days to check"
              style={{ width: 'auto', minWidth: 64 }}
            >
              {[7, 30, 60, 90].map(d => <option key={d} value={d}>{d}</option>)}
            </select>
            days
          </label>
          <button type="button" className="btn-secondary btn-sm" onClick={check} disabled={loading}>
            <RefreshCw size={14} className={loading ? 'spin' : undefined} /> {loading ? 'Checking…' : result ? 'Check again' : 'Check now'}
          </button>
        </div>
      </div>
      <p className="text-muted" style={{ margin: 0, fontSize: '0.85rem' }}>
        Compares settled, valid Fawry Tuition payments and BM USD deposits with the ones posted in A/R. The newest
        few days are left out because payments are posted by hand. Post missing ones from{' '}
        <Link to="/bulk">Bulk Operations → Fawry Live Sync</Link> (Source: Fawry or BM) using the same dates.
      </p>

      {!result && lastScheduled && (
        <div
          className={`alert ${lastScheduled.error ? 'alert-danger' : lastScheduled.ok ? 'alert-success' : 'alert-warning'}`}
          style={{ marginBottom: 0 }}
          role="status"
        >
          <div className="alert-body">
            {lastScheduled.error ? <XCircle size={16} /> : lastScheduled.ok ? <CheckCircle size={16} /> : <AlertTriangle size={16} />}
            <span>
              <strong>Last automatic check</strong> ({when(lastScheduled.run_at)}
              {lastScheduled.start_date && lastScheduled.end_date ? `, ${lastScheduled.start_date} to ${lastScheduled.end_date}` : ''}
              ): {describeRun(lastScheduled)}
              {!lastScheduled.ok && !lastScheduled.error && ' Click "Check now" for the day-by-day list.'}
            </span>
          </div>
        </div>
      )}
      {!result && !lastScheduled && (
        <p className="text-muted" style={{ margin: 0, fontSize: '0.8rem', display: 'flex', alignItems: 'center', gap: 6 }}>
          <Clock size={13} /> No automatic check has been recorded for this workspace yet.
        </p>
      )}

      {result && (
        <>
          <div className={`alert ${result.ok ? 'alert-success' : 'alert-warning'}`} style={{ marginBottom: 0 }}>
            <div className="alert-body">
              {result.ok && <CheckCircle size={16} />}
              <span>
                {result.start_date} to {result.end_date}: {result.fawry_count} Fawry payments
                ({money(result.fawry_amount)}).{' '}
                {result.unposted_count === 0
                  ? 'All are posted in A/R.'
                  : `${result.unposted_count} not posted in A/R (${money(result.unposted_amount)}) on ${result.unposted_days.length} day(s).`}
                {result.vanished_count > 0 && ` ${result.vanished_count} linked payment(s) are no longer valid in the Student Payments Database; see the card below.`}
                {result.no_student_id_count > 0 && ` ${result.no_student_id_count} payment(s) have no numeric student ID and can't be posted.`}
              </span>
            </div>
          </div>

          {result.bm && (() => {
            const bm = result.bm;
            const cur = bm.currency === 'mixed' ? '' : ` ${bm.currency}`;
            return (
              <div className={`alert ${bm.unposted_count === 0 ? 'alert-success' : 'alert-warning'}`} style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  {bm.unposted_count === 0 && <CheckCircle size={16} />}
                  <span>
                    BM deposits: {bm.deposit_count} matched to a student ({money(bm.deposit_amount)}{cur}).{' '}
                    {bm.unposted_count === 0
                      ? 'All are posted in A/R.'
                      : `${bm.unposted_count} not posted in A/R (${money(bm.unposted_amount)}${cur}) on ${bm.unposted_days.length} day(s).`}
                    {bm.unmatched_count > 0 &&
                      ` ${bm.unmatched_count} deposit(s) (${money(bm.unmatched_amount)}${cur}) are not matched to a student yet; match them in the Student Payments Database before posting.`}
                  </span>
                </div>
              </div>
            );
          })()}

          {result.unposted_days.length > 0 && (
            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Payment day</th>
                    <th className="numeric">In Fawry</th>
                    <th className="numeric">Posted in A/R</th>
                    <th className="numeric">Not posted</th>
                    <th className="numeric">Amount not posted</th>
                  </tr>
                </thead>
                <tbody>
                  {result.unposted_days.map(d => (
                    <tr key={d.date}>
                      <td className="numeric">{d.date}</td>
                      <td className="numeric">{d.fawry_count}</td>
                      <td className="numeric">{d.posted_count}</td>
                      <td className="numeric">{d.unposted_count}</td>
                      <td className="numeric">{money(d.unposted_amount)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {result.bm && result.bm.unposted_days.length > 0 && (
            <div className="table-wrapper">
              <table className="data-table" aria-label="BM deposits not posted">
                <thead>
                  <tr>
                    <th>BM deposit day</th>
                    <th className="numeric">Matched deposits</th>
                    <th className="numeric">Posted in A/R</th>
                    <th className="numeric">Not posted</th>
                    <th className="numeric">Amount not posted{result.bm.currency === 'mixed' ? '' : ` (${result.bm.currency})`}</th>
                  </tr>
                </thead>
                <tbody>
                  {result.bm.unposted_days.map(d => (
                    <tr key={d.date}>
                      <td className="numeric">{d.date}</td>
                      <td className="numeric">{d.deposit_count}</td>
                      <td className="numeric">{d.posted_count}</td>
                      <td className="numeric">{d.unposted_count}</td>
                      <td className="numeric">{money(d.unposted_amount)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}
