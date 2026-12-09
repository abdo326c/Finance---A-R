import { useState } from 'react';
import { Link } from 'react-router-dom';
import { CheckCircle, Download, RefreshCw, SearchX } from 'lucide-react';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import { downloadRowsAsExcel } from '../utils/exportExcel';

export interface MissingFawryPayment {
  student_id: number;
  student_name: string;
  fawry_ref: string;
  reference_no: string;
  term: string;
  year: number;
  currency: string;
  batch_id: string | null;
  fee_invoice_ref: string | null;
  linked_at: string | null;
  linked_by: string | null;
  fawry_status: string;
}

interface MissingFawryResponse {
  count: number;
  items: MissingFawryPayment[];
  links_checked?: number;
}

/**
 * Linked Fawry payments that Fawry no longer shows as valid and paid. A/R reads
 * those amounts live, so a voided payment silently stops counting and the
 * student's balance goes up; this card lists them so the change can be checked.
 */
export default function MissingFawryPayments() {
  const { toast } = useToast();
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<MissingFawryResponse | null>(null);

  const check = async () => {
    setLoading(true);
    try {
      const res = await api.get<MissingFawryResponse>('/api/reconciliation/missing-fawry-payments');
      setResult(res.data);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Could not check linked Fawry payments.'));
    } finally {
      setLoading(false);
    }
  };

  const exportRows = () => {
    if (!result?.items.length) return;
    downloadRowsAsExcel(
      result.items.map(i => ({
        'Student ID': i.student_id,
        'Student Name': i.student_name,
        'Fawry Ref': i.fawry_ref,
        'A/R Ref': i.reference_no,
        Term: i.term,
        Year: i.year,
        Currency: i.currency,
        'Status in Fawry': i.fawry_status,
        Batch: i.batch_id || '',
        'Fee Invoice': i.fee_invoice_ref || '',
        'Linked At': i.linked_at || '',
        'Linked By': i.linked_by || '',
      })),
      'Linked_Fawry_Payments_No_Longer_Valid',
      'No longer valid'
    );
  };

  return (
    <div className="card stack-md">
      <div className="card-header" style={{ marginBottom: 0 }}>
        <h3 className="card-title"><SearchX size={16} /> Linked Fawry payments no longer valid</h3>
        <div style={{ display: 'flex', gap: 8 }}>
          {result && result.items.length > 0 && (
            <button type="button" className="btn-secondary btn-sm" onClick={exportRows}>
              <Download size={14} /> Excel
            </button>
          )}
          <button type="button" className="btn-secondary btn-sm" onClick={check} disabled={loading}>
            <RefreshCw size={14} className={loading ? 'spin' : undefined} /> {loading ? 'Checking…' : result ? 'Check again' : 'Check now'}
          </button>
        </div>
      </div>
      <p className="text-muted" style={{ margin: 0, fontSize: '0.85rem' }}>
        Payments posted from Fawry are read live. If Fawry later voids or reverses one, it stops counting in A/R
        and the student's balance goes up. This lists those payments so the change can be reviewed.
      </p>

      {result && result.items.length === 0 && (
        <div className="alert alert-success" style={{ marginBottom: 0 }}>
          <div className="alert-body">
            <CheckCircle size={16} />
            <span>
              All {result.links_checked ?? ''} linked payments are still valid and paid in Fawry.
            </span>
          </div>
        </div>
      )}

      {result && result.items.length > 0 && (
        <div className="table-wrapper">
          <table className="data-table">
            <thead>
              <tr>
                <th>Student ID</th>
                <th>Name</th>
                <th>Fawry Ref</th>
                <th>A/R Ref</th>
                <th>Term / Year</th>
                <th>Status in Fawry</th>
                <th>Batch</th>
                <th>Linked</th>
              </tr>
            </thead>
            <tbody>
              {result.items.map(i => (
                <tr key={i.fawry_ref}>
                  <td className="numeric">
                    <Link to={`/statement?sid=${i.student_id}`}>{i.student_id}</Link>
                  </td>
                  <td>{i.student_name}</td>
                  <td className="numeric">{i.fawry_ref}</td>
                  <td className="numeric">{i.reference_no}</td>
                  <td>{i.term} {i.year}</td>
                  <td><span className="badge badge-warning">{i.fawry_status}</span></td>
                  <td className="numeric">{i.batch_id || '—'}</td>
                  <td className="numeric">{i.linked_at ? i.linked_at.slice(0, 10) : '—'}{i.linked_by ? ` · ${i.linked_by}` : ''}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
