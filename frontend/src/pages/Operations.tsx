import React, { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Send, UserCheck, AlertTriangle, ShieldCheck, Info, Receipt, CreditCard, RefreshCw, X, ArrowRight, Paperclip } from 'lucide-react';
import './Operations.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import { ATTACHMENT_ACCEPT, formatAttachmentBytes, uploadStudentAttachment, validateAttachmentFile } from '../utils/attachments';
import { canAccessWorkspace, setActiveWorkspace, type WorkspaceId } from '../utils/workspace';
import StudentAutocomplete from '../components/StudentAutocomplete';
import PageHeader from '../components/PageHeader';

interface PreviewScholarship {
  name: string;
  percentage: number;
  internal_note?: string | null;
}

interface StudentPreview {
  id: number;
  name: string;
  level?: string | null;
  college?: string;
  program?: string;
  price_per_hr: number;
  rate_currency?: string;
  rate_source?: string;
  academic_year_label?: string;
  existing_hours?: number;
  scholarships: PreviewScholarship[];
  in_current_workspace?: boolean;
  wrong_workspace?: boolean;
  other_workspace?: WorkspaceId | null;
}

const TX_TYPES = ["Payment Receipt", "Invoice", "Credit Hours Adjustment", "Other Fees", "General Adjustment"];
// Entry types whose currency the user picks; tuition-derived entries follow the student's tuition currency.
const CURRENCY_PICK_TYPES = ["Payment Receipt", "Other Fees", "General Adjustment"];

function attachmentCategoryForAction(action: string): string {
  if (action === 'Invoice' || action === 'Credit Hours Adjustment') return 'Invoice';
  if (action === 'Payment Receipt') return 'Payment Receipt';
  return 'Other';
}

export default function Operations() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const { lookups, refreshLookups } = useLookups();
  const { toast } = useToast();
  const canEdit = isEditorOrAdmin();

  const [action, setAction] = useState(TX_TYPES[0]);
  const [bypassDup, setBypassDup] = useState(false);
  const [studentId, setStudentId] = useState(searchParams.get('sid') || '');
  
  const availableTerms = lookups.terms;
  
  // Date/Term
  const [date, setDate] = useState(new Date().toISOString().split('T')[0]);
  const [termSelection, setTermSelection] = useState('');
  const [yearSelection, setYearSelection] = useState<number | null>(null);
  const term = termSelection || lookups.active_term || availableTerms[0] || 'Spring';
  const year = yearSelection ?? lookups.active_tx_year ?? lookups.years[0] ?? new Date().getFullYear();
  
  // Action specific
  const [bankName, setBankName] = useState('');
  const [bankRef, setBankRef] = useState('');
  const [amountPaid, setAmountPaid] = useState<number | ''>('');
  
  const [regHours, setRegHours] = useState<number | ''>('');
  const [description, setDescription] = useState('');
  
  const [hoursDelta, setHoursDelta] = useState<number | ''>('');
  const [feeAmount, setFeeAmount] = useState<number | ''>('');
  
  const [debit, setDebit] = useState<number | ''>('');
  const [credit, setCredit] = useState<number | ''>('');
  
  const [internalNote, setInternalNote] = useState('');
  const [currency, setCurrency] = useState<'EGP' | 'USD'>('EGP');
  const [attachmentFile, setAttachmentFile] = useState<File | null>(null);
  const attachmentInputRef = useRef<HTMLInputElement | null>(null);
  
  // Preview
  const [preview, setPreview] = useState<StudentPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  
  // Submitting
  const [submitting, setSubmitting] = useState(false);
  const [flashMsg, setFlashMsg] = useState<{type: 'success' | 'error', text: string} | null>(null);

  const fetchPreview = useCallback(async (signal?: AbortSignal) => {
    setPreviewLoading(true);
    try {
      const res = await api.get<StudentPreview>(`/api/operations/preview/${studentId}`, {
        params: { term, year },
        signal,
      });
      setPreview(res.data);
    } catch {
      if (!signal?.aborted) setPreview(null);
    } finally {
      if (!signal?.aborted) setPreviewLoading(false);
    }
  }, [studentId, term, year]);

  // Fetch Preview once a whole student ID (6+ digits) is entered; a newer ID cancels
  // the request for the previous one.
  useEffect(() => {
    const controller = new AbortController();
    const delayDebounceFn = setTimeout(() => {
      if (/^\d{6,}$/.test(studentId.trim()) && term && year) {
        void fetchPreview(controller.signal);
      } else {
        setPreview(null);
      }
    }, 500);

    return () => {
      clearTimeout(delayDebounceFn);
      if (!controller.signal.aborted) {
        controller.abort();
        setPreviewLoading(false);
      }
    };
  }, [studentId, term, year, fetchPreview]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit) {
      toast.error("Read-only users cannot post transactions.");
      return;
    }
    if (!studentId || isNaN(Number(studentId))) {
      setFlashMsg({ type: 'error', text: "Please enter a valid Student ID." });
      return;
    }
    const amountError = (() => {
      const positive = (v: number | '') => v !== '' && Number.isFinite(Number(v)) && Number(v) > 0;
      if (action === "Payment Receipt" && !positive(amountPaid)) return "Payment amount must be greater than zero.";
      if (action === "Other Fees" && !positive(feeAmount)) return "Fee amount must be greater than zero.";
      if (action === "Invoice" && !positive(regHours)) return "Registered hours must be greater than zero.";
      if (action === "Credit Hours Adjustment" && (hoursDelta === '' || Number(hoursDelta) === 0)) return "Hours change cannot be zero.";
      if (action === "General Adjustment") {
        const dr = Number(debit) || 0;
        const cr = Number(credit) || 0;
        if (dr < 0 || cr < 0) return "Debit and credit cannot be negative.";
        if (dr === 0 && cr === 0) return "Enter a debit or a credit amount.";
      }
      return null;
    })();
    if (amountError) {
      setFlashMsg({ type: 'error', text: amountError });
      return;
    }

    setSubmitting(true);
    setFlashMsg(null);
    
    try {
      const payload = {
        action_type: action,
        student_id: Number(studentId),
        date,
        term,
        year,
        bypass_dup: bypassDup,
        bank_name: bankName,
        bank_ref: bankRef,
        amount_paid: Number(amountPaid) || 0,
        reg_hours: Number(regHours) || 0,
        description,
        hours_delta: Number(hoursDelta) || 0,
        fee_amount: Number(feeAmount) || 0,
        debit: Number(debit) || 0,
        credit: Number(credit) || 0,
        internal_note: internalNote,
        currency: CURRENCY_PICK_TYPES.includes(action) ? currency : undefined,
      };
      
      const res = await api.post<{ message: string; reference_no?: string | null }>('/api/operations/transaction', payload);

      if (attachmentFile) {
        try {
          await uploadStudentAttachment({
            studentId,
            file: attachmentFile,
            category: attachmentCategoryForAction(action),
            referenceNo: res.data?.reference_no,
            notes: description.trim() || internalNote.trim() || `${action} — ${term} ${year}`,
          });
          toast.success(`${res.data.message} (Attachment saved)`);
          setFlashMsg({ type: 'success', text: `${res.data.message} (Attachment saved)` });
        } catch (attErr: unknown) {
          toast.success(res.data.message);
          toast.warning(`Transaction posted, but attachment upload failed: ${getApiErrorMessage(attErr, 'Upload error')}`);
          setFlashMsg({ type: 'success', text: res.data.message });
        }
      } else {
        toast.success(res.data.message);
        setFlashMsg({ type: 'success', text: res.data.message });
      }
      setAmountPaid('');
      setRegHours('');
      setHoursDelta('');
      setDebit('');
      setCredit('');
      setFeeAmount('');
      setAttachmentFile(null);
      if (attachmentInputRef.current) attachmentInputRef.current.value = '';
      
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err, "An error occurred while posting the transaction.");
      toast.error(msg);
      setFlashMsg({ type: 'error', text: msg });
    } finally {
      setSubmitting(false);
    }
  };

  const renderSandbox = () => {
    if (previewLoading) {
      return (
        <div className="ops-empty">
          <div className="spinner-large" />
          <span>Loading student data...</span>
        </div>
      );
    }
    if (!preview && studentId) {
      return (
        <div className="alert alert-danger" style={{ marginBottom: 0 }}>
          <div className="alert-body"><AlertTriangle size={16} /> Student not found or invalid ID.</div>
        </div>
      );
    }
    if (!preview) {
      return (
        <div className="ops-empty">
          <Info size={20} />
          <span>Enter a registered Student ID to trigger the interactive cost preview.</span>
        </div>
      );
    }
    if (preview.wrong_workspace && preview.other_workspace) {
      const targetWs = preview.other_workspace;
      const targetCode = targetWs.toUpperCase();
      const canSwitch = canAccessWorkspace(targetWs);
      return (
        <div className="alert alert-warning animate-fade-in" style={{ marginBottom: 0 }}>
          <div className="alert-body" style={{ flexDirection: 'column', alignItems: 'flex-start', gap: '10px' }}>
            <div className="row-gap">
              <AlertTriangle size={18} />
              <span>
                <strong>{preview.name} ({preview.id})</strong> is registered in the <strong>{targetCode}</strong> module ({preview.college || '—'} &middot; {preview.program || '—'}). Transactions for this student cannot be posted here.
              </span>
            </div>
            {canSwitch ? (
              <button
                type="button"
                className="btn-primary btn-sm"
                onClick={() => {
                  setActiveWorkspace(targetWs);
                  void refreshLookups();
                  navigate(`/operations?sid=${encodeURIComponent(String(preview.id))}`, { replace: true });
                }}
              >
                <ArrowRight size={14} /> Switch to {targetCode} &amp; Open Student
              </button>
            ) : (
              <span className="text-muted" style={{ fontSize: '0.82rem' }}>
                Your account does not have access to the {targetCode} module.
              </span>
            )}
          </div>
        </div>
      );
    }

    const rate = preview.price_per_hr || 0;
    const tuitionCur = preview.rate_currency || 'EGP';
    let actionPreview = null;

    if (action === "Invoice" && Number(regHours) > 0) {
      const total_pct = preview.scholarships.reduce((acc: number, s) => acc + s.percentage, 0);
      const effective_pct = Math.min(100.0, total_pct);

      const gross_tuition = Number(regHours) * rate;
      const discount_amt = gross_tuition * (effective_pct / 100.0);
      const net_tuition = gross_tuition - discount_amt;

      actionPreview = (
        <div className="ops-sandbox-card ops-invoice">
          <h4><Receipt size={16} /> Tuition Billing Summary</h4>
          <div className="ops-sandbox-row">
            <span>Gross Tuition Cost</span>
            <strong>{gross_tuition.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {tuitionCur}</strong>
          </div>
          <div className="ops-sandbox-row text-danger">
            <span>Scholarship Deductions ({effective_pct.toFixed(1)}%)</span>
            <strong>-{discount_amt.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {tuitionCur}</strong>
          </div>
          <hr />
          <div className="ops-sandbox-row ops-sandbox-total text-primary">
            <span>Projected Net Billing</span>
            <strong>+{net_tuition.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {tuitionCur}</strong>
          </div>
          {preview.scholarships.length > 0 && (
            <div className="ops-policies">
              <p className="ops-policies-title">Active Policies Applied</p>
              <ul>
                {preview.scholarships.map((s, idx) => (
                  <li key={idx}><strong>{s.name}</strong>: {s.percentage.toFixed(1)}% {s.internal_note ? `(${s.internal_note})` : ''}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      );
    } else if (action === "Payment Receipt" && Number(amountPaid) > 0) {
      actionPreview = (
        <div className="ops-sandbox-card ops-payment">
          <h4><CreditCard size={16} /> Payment Receipt Summary</h4>
          <div className="ops-sandbox-row ops-sandbox-total text-success">
            <span>Account Credit Receipt</span>
            <strong>-{Number(amountPaid).toLocaleString('en-EG', { minimumFractionDigits: 2 })} {currency}</strong>
          </div>
          <small className="text-muted">Ledger balance will decrease by this amount.</small>
        </div>
      );
    } else if (action === "Credit Hours Adjustment" && Number(hoursDelta) !== 0) {
      const adj_val = Number(hoursDelta) * rate;
      const isPositive = adj_val > 0;

      actionPreview = (
        <div className="ops-sandbox-card ops-adj">
          <h4><RefreshCw size={16} /> Adjustment Summary</h4>
          <div className="ops-sandbox-row">
            <span>Adjustment Hours</span>
            <strong>{Number(hoursDelta) > 0 ? '+' : ''}{hoursDelta} CH</strong>
          </div>
          <div className={`ops-sandbox-row ops-sandbox-total ${isPositive ? 'text-danger' : 'text-success'}`}>
            <span>Projected Impact</span>
            <strong>{isPositive ? '+' : ''}{adj_val.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {tuitionCur}</strong>
          </div>
        </div>
      );
    }

    return (
      <div className="stack-md animate-fade-in">
        <div className="ops-student-badge">
          <UserCheck size={20} className="text-success" />
          <div>
            <h3 style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
              <span>{preview.name}</span>
              {preview.level && (
                <span className={`badge ${preview.level === 'PG' ? 'badge-warning' : 'badge-info'}`}>{preview.level}</span>
              )}
            </h3>
            <p>{preview.college || "—"} &middot; {preview.program || "—"}</p>
            <div className="row-gap" style={{ flexWrap: 'wrap', marginTop: '4px' }}>
              <span className="ops-rate-pill">Tuition Rate: {rate.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {tuitionCur} / hr</span>
              <span className={`badge ${preview.rate_source === 'missing' ? 'badge-danger' : 'badge-info'}`}>
                {preview.rate_source === 'policy' || preview.rate_source === 'policy_default_ug'
                  ? `Policy ${preview.academic_year_label || ''}`
                  : preview.rate_source === 'student_override'
                  ? 'Custom Override'
                  : preview.rate_source === 'student_fallback'
                  ? 'Student Fallback'
                  : 'Rate Missing'}
              </span>
            </div>
          </div>
        </div>
        {actionPreview}
      </div>
    );
  };

  return (
    <div className="page-container">
      <PageHeader
        title="Post Manual Transaction"
        subtitle="Execute secure accounting operations with live sandbox validation."
      />

      {flashMsg && (
        <div className={`alert ${flashMsg.type === 'error' ? 'alert-danger' : 'alert-success'} animate-fade-in`}>
          <div className="alert-body">
            {flashMsg.type === 'error' ? <AlertTriangle size={18} /> : <ShieldCheck size={18} />}
            <span>{flashMsg.text}</span>
          </div>
          <button type="button" className="btn-icon" onClick={() => setFlashMsg(null)} aria-label="Dismiss notification">
            <X size={16} />
          </button>
        </div>
      )}

      <div className="ops-layout">
        <section className="card">
          <div className="card-header">
            <h2 className="card-title"><Receipt size={16} /> Transaction Entry</h2>
          </div>

          <form onSubmit={handleSubmit} className="stack-md">
            <div className="form-group">
              <label>Action Type</label>
              <select
                value={action}
                onChange={e => {
                  setAction(e.target.value);
                  if (e.target.value === "Invoice") setDescription("Tuition Invoice");
                  else setDescription("");
                }}
              >
                {TX_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            </div>

            <label className="checkbox-label text-warning">
              <input
                type="checkbox"
                checked={bypassDup}
                onChange={e => setBypassDup(e.target.checked)}
              />
              <AlertTriangle size={15} /> Bypass Duplicate Check (force posting)
            </label>

            <div className="form-grid cols-2">
              <div className="form-group">
                <label>Student (ID or Name)</label>
                <StudentAutocomplete
                  value={studentId}
                  onChange={setStudentId}
                  placeholder="Search ID or name..."
                  required
                />
              </div>
              <div className="form-group">
                <label>Date</label>
                <input type="date" value={date} onChange={e => setDate(e.target.value)} required />
              </div>
              <div className="form-group">
                <label>Term</label>
                <select value={term} onChange={e => setTermSelection(e.target.value)} required>
                  <option value="" disabled>Select</option>
                  {availableTerms.map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Year</label>
                <input
                  type="number"
                  value={year}
                  onChange={e => setYearSelection(parseInt(e.target.value) || new Date().getFullYear())}
                  required
                />
              </div>
            </div>

            <div className="ops-dynamic">
              {CURRENCY_PICK_TYPES.includes(action) && (
                <div className="form-group">
                  <label>Currency</label>
                  <select value={currency} onChange={e => setCurrency(e.target.value as 'EGP' | 'USD')}>
                    <option value="EGP">EGP</option>
                    <option value="USD">USD</option>
                  </select>
                </div>
              )}
              {action === "Payment Receipt" && (
                <>
                  <div className="form-grid cols-2">
                    <div className="form-group">
                      <label>Bank Name</label>
                      <input type="text" value={bankName} onChange={e => setBankName(e.target.value)} />
                    </div>
                    <div className="form-group">
                      <label>Bank Ref No</label>
                      <input type="text" value={bankRef} onChange={e => setBankRef(e.target.value)} />
                    </div>
                  </div>
                  <div className="form-group">
                    <label>Amount Paid ({currency})</label>
                    <input type="number" min="0" step="0.01" value={amountPaid} onChange={e => setAmountPaid(e.target.value === '' ? '' : Number(e.target.value))} required />
                  </div>
                </>
              )}

              {action === "Invoice" && (
                <>
                  <div className="form-group">
                    <label>Registered Credit Hours</label>
                    <input type="number" min="0" step="1" value={regHours} onChange={e => setRegHours(e.target.value === '' ? '' : Number(e.target.value))} required />
                  </div>
                  <div className="form-group">
                    <label>Description</label>
                    <input type="text" value={description} onChange={e => setDescription(e.target.value)} required />
                  </div>
                </>
              )}

              {action === "Credit Hours Adjustment" && (
                <div className="form-group">
                  <label>Hours Delta (+/−)</label>
                  <input type="number" step="0.5" value={hoursDelta} onChange={e => setHoursDelta(e.target.value === '' ? '' : Number(e.target.value))} required />
                </div>
              )}

              {action === "Other Fees" && (
                <>
                  <div className="form-group">
                    <label>Fee Amount ({currency})</label>
                    <input type="number" min="0" step="0.01" value={feeAmount} onChange={e => setFeeAmount(e.target.value === '' ? '' : Number(e.target.value))} required />
                  </div>
                  <div className="form-group">
                    <label>Description</label>
                    <input type="text" value={description} onChange={e => setDescription(e.target.value)} required />
                  </div>
                </>
              )}

              {action === "General Adjustment" && (
                <>
                  <div className="form-grid cols-2">
                    <div className="form-group">
                      <label>Debit ({currency})</label>
                      <input type="number" min="0" step="0.01" value={debit} onChange={e => setDebit(e.target.value === '' ? '' : Number(e.target.value))} required />
                    </div>
                    <div className="form-group">
                      <label>Credit ({currency})</label>
                      <input type="number" min="0" step="0.01" value={credit} onChange={e => setCredit(e.target.value === '' ? '' : Number(e.target.value))} required />
                    </div>
                  </div>
                  <div className="form-group">
                    <label>Description</label>
                    <input type="text" value={description} onChange={e => setDescription(e.target.value)} required />
                  </div>
                </>
              )}

              <div className="form-group">
                <label>Internal Note (Optional)</label>
                <input type="text" value={internalNote} onChange={e => setInternalNote(e.target.value)} placeholder="Will not be printed on student statements" />
              </div>

              <div className="form-group">
                <label htmlFor="ops-attachment-file">Supporting Document / Attachment (Optional)</label>
                <div className="row-gap" style={{ alignItems: 'center', flexWrap: 'wrap' }}>
                  <input
                    ref={attachmentInputRef}
                    id="ops-attachment-file"
                    type="file"
                    accept={ATTACHMENT_ACCEPT}
                    style={{ display: 'none' }}
                    onChange={(e) => {
                      const picked = e.target.files?.[0];
                      if (!picked) return;
                      const err = validateAttachmentFile(picked);
                      if (err) {
                        toast.warning(err);
                        e.target.value = '';
                        return;
                      }
                      setAttachmentFile(picked);
                    }}
                  />
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => attachmentInputRef.current?.click()}
                  >
                    <Paperclip size={14} /> {attachmentFile ? 'Change Document' : 'Attach PDF / Image'}
                  </button>
                  {attachmentFile && (
                    <span className="row-gap" style={{ gap: '6px', fontSize: '0.84rem' }}>
                      <strong>{attachmentFile.name}</strong>
                      <span className="text-muted numeric">({formatAttachmentBytes(attachmentFile.size)})</span>
                      <button
                        type="button"
                        className="btn-icon"
                        title="Remove attachment"
                        onClick={() => {
                          setAttachmentFile(null);
                          if (attachmentInputRef.current) attachmentInputRef.current.value = '';
                        }}
                      >
                        <X size={14} />
                      </button>
                    </span>
                  )}
                </div>
              </div>
            </div>

            <button type="submit" className="btn-primary btn-block" disabled={submitting || !canEdit || Boolean(preview?.wrong_workspace)}>
              {submitting ? <span className="spinner-small" /> : <Send size={16} />}
              {preview?.wrong_workspace && preview.other_workspace
                ? `Wrong Module — Registered in ${preview.other_workspace.toUpperCase()}`
                : canEdit
                ? 'Process Transaction'
                : 'Read-Only Access'}
            </button>
          </form>
        </section>

        <section className="card">
          <div className="card-header">
            <h2 className="card-title"><Info size={16} /> Live Cost & Policy Sandbox</h2>
          </div>
          {renderSandbox()}
        </section>
      </div>
    </div>
  );
}
