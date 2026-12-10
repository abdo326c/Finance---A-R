import { useState } from 'react';
import { Link } from 'react-router-dom';
import { CalendarCheck, CheckCircle, RefreshCw } from 'lucide-react';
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
}

const money = (n: number) => n.toLocaleString('en-EG', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/**
 * Per payment day: settled Fawry Tuition payments vs the ones posted in A/R.
 * The same check runs every morning from GitHub and fails when they disagree.
 */
export default function FawryDailyCheck() {
  const { toast } = useToast();
  const [loading, setLoading] = useState(false);
  const [days, setDays] = useState(30);
  const [result, setResult] = useState<FawryDailyCheckResult | null>(null);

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
        <h3 className="card-title"><CalendarCheck size={16} /> Fawry vs A/R by payment day</h3>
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
        Compares settled, valid Fawry Tuition payments with the ones posted in A/R. The newest few days are left
        out because payments are posted by hand. Post missing ones from{' '}
        <Link to="/bulk">Bulk Operations → Fawry Live Sync</Link> using the same dates.
      </p>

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
                {result.vanished_count > 0 && ` ${result.vanished_count} linked payment(s) are no longer valid in Fawry; see the card below.`}
                {result.no_student_id_count > 0 && ` ${result.no_student_id_count} payment(s) have no numeric student ID and can't be posted.`}
              </span>
            </div>
          </div>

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
        </>
      )}
    </div>
  );
}
