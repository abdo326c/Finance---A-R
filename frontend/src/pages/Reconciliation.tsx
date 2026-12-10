import React, { useState } from 'react';
import { UploadCloud, RefreshCw, AlertTriangle, AlertCircle, CheckCircle, XCircle, FileSearch, ShieldAlert, Wrench, Info, FlaskConical, FileText, GraduationCap, CreditCard, Settings, Calendar, Target } from 'lucide-react';
import './Reconciliation.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';
import MissingFawryPayments from '../components/MissingFawryPayments';
import FawryDailyCheck from '../components/FawryDailyCheck';

interface ReconMismatchRecord {
  student_id: string;
  name: string;
  pc_charges: number;
  pc_discounts: number;
  pc_payments: number;
  pc_balance: number;
  loc_charges: number;
  loc_discounts: number;
  loc_payments: number;
  loc_balance: number;
  discrepancy: number;
  is_disputed: boolean;
  dispute_notes: string;
}

interface ReconMissingLocalRecord {
  student_id: string;
  name: string;
  pc_charges: number;
  pc_payments: number;
  pc_balance: number;
}

interface ReconResult {
  matched: Array<Record<string, unknown>>;
  mismatched: ReconMismatchRecord[];
  missing_local: ReconMissingLocalRecord[];
  missing_ext: Array<Record<string, unknown>>;
  currency?: string;
}

export default function Reconciliation() {
  const { lookups } = useLookups();
  const { toast, confirm } = useToast();
  const canEdit = isEditorOrAdmin();
  const terms = lookups.terms;
  const years = lookups.years;
  
  // Form State
  const [targetTermSel, setTargetTermSel] = useState('');
  const [targetYearSel, setTargetYearSel] = useState('');
  const targetTerm = targetTermSel || terms[1] || terms[0] || '';
  const targetYear = targetYearSel || (years[0] ? years[0].toString() : '');

  const [reconMode, setReconMode] = useState('PowerCampus ⇆ Local A/R Database');
  const [currency, setCurrency] = useState<'EGP' | 'USD'>('EGP');
  const [cohortScope, setCohortScope] = useState('Active Local Student Cohort Only');
  const [enableChargeDate, setEnableChargeDate] = useState(false);
  const currentYear = new Date().getFullYear();
  const [payCutoff, setPayCutoff] = useState(`${currentYear}-03-18`);
  const [chargeCutoff, setChargeCutoff] = useState(`${currentYear}-03-18`);
  const [file, setFile] = useState<File | null>(null);
  
  // Mapping
  const [idCol, setIdCol] = useState('PEOPLE_ORG_ID');
  const [fnameCol, setFnameCol] = useState('FIRST_NAME');
  const [lnameCol, setLnameCol] = useState('LAST_NAME');
  const [typeCol, setTypeCol] = useState('CHARGE_CREDIT_TYPE');
  const [amountCol, setAmountCol] = useState('AMOUNT');
  const [dateCol, setDateCol] = useState('ENTRY_DATE');
  const descCol = 'CRG_CRD_DESC';
  const codeCol = 'CHARGE_CREDIT_CODE';
  const [termCol, setTermCol] = useState('ACADEMIC_TERM');
  const [yearCol, setYearCol] = useState('ACADEMIC_YEAR');

  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<ReconResult | null>(null);
  const [errorMsg, setErrorMsg] = useState('');

  // Resolution Inspector State
  const [selectedAuditId, setSelectedAuditId] = useState<string>('');
  const [simActive, setSimActive] = useState(false);

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files && e.target.files[0]) {
      setFile(e.target.files[0]);
    }
  };

  const runAnalysis = async () => {
    if (!file) {
      setErrorMsg("Please upload a file to begin.");
      return;
    }
    setLoading(true);
    setErrorMsg('');
    setResult(null);
    setSelectedAuditId('');
    
    const formData = new FormData();
    formData.append('file', file);
    formData.append('target_term', targetTerm);
    formData.append('target_year', targetYear.toString());
    formData.append('recon_mode', reconMode);
    formData.append('currency', currency);
    formData.append('cohort_scope', cohortScope);
    if (payCutoff) formData.append('pay_cutoff', payCutoff);
    formData.append('enable_charge_date', enableChargeDate.toString());
    if (enableChargeDate && chargeCutoff) formData.append('charge_cutoff', chargeCutoff);
    
    formData.append('id_col', idCol);
    formData.append('fname_col', fnameCol);
    formData.append('lname_col', lnameCol);
    formData.append('type_col', typeCol);
    formData.append('amount_col', amountCol);
    formData.append('date_col', dateCol);
    formData.append('desc_col', descCol);
    formData.append('code_col', codeCol);
    formData.append('term_col', termCol);
    formData.append('year_col', yearCol);

    try {
      const response = await api.post<ReconResult>('/api/reconciliation/analyze', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      setResult(response.data);
    } catch (error: unknown) {
      const msg = getApiErrorMessage(error, "Reconciliation analysis failed");
      setErrorMsg(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  };

  const handleAnalyze = async (e: React.FormEvent) => {
    e.preventDefault();
    await runAnalysis();
  };

  const handleDisputeUpdate = async (studentId: number, isDisputed: boolean, notes: string) => {
    if (!canEdit) return;
    try {
      await api.post(`/api/reconciliation/dispute/${studentId}`, { is_disputed: isDisputed, notes });
      toast.success("Dispute status saved successfully.");
      if (result) {
        setResult({
          ...result,
          mismatched: result.mismatched.map(m => m.student_id === studentId.toString() ? { ...m, is_disputed: isDisputed, dispute_notes: notes } : m)
        });
      }
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, "Failed to update dispute status."));
    }
  };

  const activeCurrency = result?.currency || currency;

  const handleResolve = async (studentId: number, action: string, amount: number) => {
    if (!canEdit) return;
    const ok = await confirm({
      title: 'Apply Reconciliation Adjustment?',
      message: `Are you sure you want to safe-import a ${action} of ${amount.toLocaleString()} ${activeCurrency} for Student ${studentId}?`,
      confirmLabel: 'Import Adjustment',
      variant: 'primary',
    });
    if (!ok) return;
    try {
      await api.post(`/api/reconciliation/resolve/${action}`, {
        student_id: studentId, term: targetTerm, year: parseInt(targetYear), amount, currency: activeCurrency
      });
      toast.success("Resolution imported successfully!");
      await runAnalysis();
    } catch (error: unknown) {
      toast.error(getApiErrorMessage(error, "Resolution failed."));
    }
  };

  const renderInspector = () => {
    if (!result || !selectedAuditId) return null;
    const item = result.mismatched.find(m => m.student_id === selectedAuditId);
    if (!item) return null;

    const chgDiff = item.pc_charges - item.loc_charges;
    const dscDiff = item.pc_discounts - item.loc_discounts;
    const pmtDiff = item.pc_payments - item.loc_payments;

    return (
      <div className="recon-inspector stack-md animate-fade-in" style={{ marginTop: '20px' }}>
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Wrench size={17} /> Diagnostics for {item.name} ({item.student_id})</h3>
          <span className="badge badge-danger">Total Diff: {item.discrepancy > 0 ? '+' : ''}{item.discrepancy.toLocaleString('en-EG', { minimumFractionDigits: 2 })} {activeCurrency}</span>
        </div>

        {item.is_disputed && (
          <div className="alert alert-danger" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <ShieldAlert size={18} />
              <div>
                <strong>Account Flagged: Under Dispute</strong>
                <div>Notes: {item.dispute_notes}</div>
              </div>
            </div>
          </div>
        )}

        {canEdit && (
          <div className="card stack-sm" style={{ padding: '14px 16px' }}>
            <label className="checkbox-label">
              <input type="checkbox" checked={item.is_disputed} onChange={e => handleDisputeUpdate(parseInt(item.student_id), e.target.checked, item.dispute_notes)} />
              <AlertTriangle size={15} className="text-warning" /> Flag student ledger under dispute
            </label>
            <input
              key={item.student_id}
              type="text"
              placeholder="Dispute & Follow-up Notes..."
              defaultValue={item.dispute_notes}
              onBlur={e => {
                if (e.target.value !== item.dispute_notes) {
                  void handleDisputeUpdate(parseInt(item.student_id), item.is_disputed, e.target.value);
                }
              }}
            />
          </div>
        )}

        <div className="form-grid cols-3">
          <div className="recon-diag-step">
            <h4>Step 1: Tuition Charges</h4>
            <p>PowerCampus: <b>{item.pc_charges.toLocaleString()} {activeCurrency}</b></p>
            <p>Local A/R: <b>{item.loc_charges.toLocaleString()} {activeCurrency}</b></p>
            <div>
              {Math.abs(chgDiff) < 0.01 ? (
                <span className="badge badge-success"><CheckCircle size={13} /> Charges Match</span>
              ) : (
                <span className="badge badge-danger"><XCircle size={13} /> Mismatch: {chgDiff > 0 ? '+' : ''}{chgDiff.toLocaleString()} {activeCurrency}</span>
              )}
            </div>
          </div>
          <div className="recon-diag-step">
            <h4>Step 2: Scholarships</h4>
            <p>PowerCampus: <b>{item.pc_discounts.toLocaleString()} {activeCurrency}</b></p>
            <p>Local A/R: <b>{item.loc_discounts.toLocaleString()} {activeCurrency}</b></p>
            <div>
              {Math.abs(dscDiff) < 0.01 ? (
                <span className="badge badge-success"><CheckCircle size={13} /> Discounts Match</span>
              ) : (
                <span className="badge badge-danger"><XCircle size={13} /> Mismatch: {dscDiff > 0 ? '+' : ''}{dscDiff.toLocaleString()} {activeCurrency}</span>
              )}
            </div>
          </div>
          <div className="recon-diag-step">
            <h4>Step 3: Payments &amp; Receipts</h4>
            <p>PowerCampus: <b>{item.pc_payments.toLocaleString()} {activeCurrency}</b></p>
            <p>Local A/R: <b>{item.loc_payments.toLocaleString()} {activeCurrency}</b></p>
            <div>
              {Math.abs(pmtDiff) < 0.01 ? (
                <span className="badge badge-success"><CheckCircle size={13} /> Payments Match</span>
              ) : (
                <span className="badge badge-danger"><XCircle size={13} /> Mismatch: {pmtDiff > 0 ? '+' : ''}{pmtDiff.toLocaleString()} {activeCurrency}</span>
              )}
            </div>
          </div>
        </div>

        {pmtDiff > 0 && (
          <div className="alert alert-info" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <Info size={16} />
              <span><b>Live Transaction Detected</b>: A payment of {pmtDiff.toLocaleString()} {activeCurrency} was processed externally but is missing locally.</span>
            </div>
          </div>
        )}

        <div>
          <label className="checkbox-label text-primary" style={{ fontWeight: 600 }}>
            <input type="checkbox" checked={simActive} onChange={e => setSimActive(e.target.checked)} />
            <FlaskConical size={16} /> Open &lsquo;Before vs. After&rsquo; Ledger Simulation Sandbox &amp; Remedies
          </label>
        </div>

        {simActive && (
          <div className="card stack-md">
            <p className="text-muted" style={{ margin: 0, fontSize: '0.85rem' }}>
              Simulated transition preview showing what your Local A/R ledgers will look like after executing imports.
            </p>

            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Financial Dimension</th>
                    <th className="num-col">Current Local</th>
                    <th className="num-col">Remedy Effect</th>
                    <th className="num-col">Projected Local</th>
                    <th className="num-col">PowerCampus Target</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td><span className="row-gap"><FileText size={15} className="text-primary" /> Tuition Charges (Debits)</span></td>
                    <td className="num-col">{item.loc_charges.toLocaleString()}</td>
                    <td className="num-col">{Math.abs(chgDiff) >= 0.01 ? chgDiff.toLocaleString() : '—'}</td>
                    <td className="num-col">{(item.loc_charges + (Math.abs(chgDiff) >= 0.01 ? chgDiff : 0)).toLocaleString()}</td>
                    <td className="num-col">{item.pc_charges.toLocaleString()}</td>
                    <td>
                      {Math.abs(chgDiff) >= 0.01 && canEdit ? (
                        <button type="button" onClick={() => handleResolve(parseInt(item.student_id), 'charge', chgDiff)} className="btn-primary btn-sm">Import Charge</button>
                      ) : <span className="badge badge-success">{Math.abs(chgDiff) < 0.01 ? 'Matched' : 'Read-Only'}</span>}
                    </td>
                  </tr>
                  <tr>
                    <td><span className="row-gap"><GraduationCap size={15} style={{ color: 'var(--accent-color)' }} /> Scholarships (Credits)</span></td>
                    <td className="num-col">{item.loc_discounts.toLocaleString()}</td>
                    <td className="num-col">{Math.abs(dscDiff) >= 0.01 ? dscDiff.toLocaleString() : '—'}</td>
                    <td className="num-col">{(item.loc_discounts + (Math.abs(dscDiff) >= 0.01 ? dscDiff : 0)).toLocaleString()}</td>
                    <td className="num-col">{item.pc_discounts.toLocaleString()}</td>
                    <td>
                      {Math.abs(dscDiff) >= 0.01 && canEdit ? (
                        <button type="button" onClick={() => handleResolve(parseInt(item.student_id), 'discount', dscDiff)} className="btn-primary btn-sm">Import Discount</button>
                      ) : <span className="badge badge-success">{Math.abs(dscDiff) < 0.01 ? 'Matched' : 'Read-Only'}</span>}
                    </td>
                  </tr>
                  <tr>
                    <td><span className="row-gap"><CreditCard size={15} className="text-success" /> Payments &amp; Receipts (Credits)</span></td>
                    <td className="num-col">{item.loc_payments.toLocaleString()}</td>
                    <td className="num-col">{Math.abs(pmtDiff) >= 0.01 ? pmtDiff.toLocaleString() : '—'}</td>
                    <td className="num-col">{(item.loc_payments + (Math.abs(pmtDiff) >= 0.01 ? pmtDiff : 0)).toLocaleString()}</td>
                    <td className="num-col">{item.pc_payments.toLocaleString()}</td>
                    <td>
                      {Math.abs(pmtDiff) >= 0.01 && canEdit ? (
                        <button type="button" onClick={() => handleResolve(parseInt(item.student_id), 'payment', pmtDiff)} className="btn-success btn-sm">Import Payment</button>
                      ) : <span className="badge badge-success">{Math.abs(pmtDiff) < 0.01 ? 'Matched' : 'Read-Only'}</span>}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            {canEdit && Math.abs(item.discrepancy) < 10 && Math.abs(item.discrepancy) > 0 && (
              <div className="row-between">
                <span className="text-muted" style={{ fontSize: '0.85rem' }}>This looks like a small rounding variance.</span>
                <button type="button" onClick={() => handleResolve(parseInt(item.student_id), 'adjustment', item.discrepancy)} className="btn-primary btn-sm">
                  Post Penny Adjustment
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="page-container">
      <PageHeader
        title="Account Reconciliation Hub"
        subtitle="Bridge PowerCampus, Local A/R, and Dynamics ERP ledgers to isolate balance discrepancies."
      />

      <div className="stack-lg">
        <FawryDailyCheck />
        <MissingFawryPayments />

        <form className="card stack-lg" onSubmit={handleAnalyze}>
          {errorMsg && (
            <div className="alert alert-danger" style={{ marginBottom: 0 }}>
              <div className="alert-body"><AlertTriangle size={16} /><span>{errorMsg}</span></div>
            </div>
          )}

          <div className="form-grid cols-3">
            <div className="stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title"><Settings size={16} /> Settings</h3>
              </div>
              <div className="form-group">
                <label>Target Term</label>
                <select value={targetTerm} onChange={e => setTargetTermSel(e.target.value)} required>
                  {terms.map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Target Year</label>
                <select value={targetYear} onChange={e => setTargetYearSel(e.target.value)} required>
                  {years.map(y => <option key={y} value={y}>{y}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Reconciliation Mode</label>
                <select value={reconMode} onChange={e => setReconMode(e.target.value)}>
                  <option>PowerCampus ⇆ Local A/R Database</option>
                  <option>Local A/R Database ⇆ Microsoft Dynamics 365</option>
                </select>
              </div>
              <div className="form-group">
                <label>Currency</label>
                <select value={currency} onChange={e => setCurrency(e.target.value as 'EGP' | 'USD')}>
                  <option value="EGP">EGP</option>
                  <option value="USD">USD</option>
                </select>
              </div>
            </div>

            <div className="stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title"><Calendar size={16} /> Date Filters</h3>
              </div>
              <div className="form-group">
                <label>Include Payments ON or AFTER</label>
                <input type="date" value={payCutoff} onChange={e => setPayCutoff(e.target.value)} />
              </div>
              <label className="checkbox-label">
                <input type="checkbox" checked={enableChargeDate} onChange={e => setEnableChargeDate(e.target.checked)} />
                Filter Charges by Date?
              </label>
              {enableChargeDate && (
                <div className="form-group">
                  <label>Include Charges ON or AFTER</label>
                  <input type="date" value={chargeCutoff} onChange={e => setChargeCutoff(e.target.value)} />
                </div>
              )}
            </div>

            <div className="stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title"><Target size={16} /> Cohort Scope</h3>
              </div>
              <div className="stack-sm">
                <label className="recon-radio-card">
                  <input type="radio" name="cohort" value="Active Local Student Cohort Only" checked={cohortScope === 'Active Local Student Cohort Only'} onChange={e => setCohortScope(e.target.value)} />
                  <div>
                    <strong>Active Local Student Cohort Only</strong>
                    <p>Recommended — filters out foreign PowerCampus categories.</p>
                  </div>
                </label>
                <label className="recon-radio-card">
                  <input type="radio" name="cohort" value="All Uploaded PowerCampus Student Records" checked={cohortScope === 'All Uploaded PowerCampus Student Records'} onChange={e => setCohortScope(e.target.value)} />
                  <div>
                    <strong>All Uploaded Records</strong>
                    <p>Full cross-system audit of all CSV rows.</p>
                  </div>
                </label>
              </div>
            </div>
          </div>

          <div className="stack-md" style={{ borderTop: '1px solid var(--border-color)', paddingTop: '18px' }}>
            <h3 className="card-title"><UploadCloud size={16} /> Upload External Ledger Export</h3>
            <label className={`dropzone ${file ? 'has-file' : ''}`}>
              <input type="file" accept=".csv, .xlsx" onChange={handleFileChange} required className="dropzone-input" />
              <UploadCloud size={24} />
              <span className="dropzone-title">{file ? file.name : 'Drag and drop or click to select Excel / CSV file'}</span>
              <span className="dropzone-sub">Supported formats: .csv, .xlsx</span>
            </label>

            <details className="recon-details">
              <summary><Settings size={14} /> CSV Column Mapping (Verify or Adjust Columns)</summary>
              <div className="recon-details-grid">
                <div className="form-group"><label>ID Col</label><input type="text" value={idCol} onChange={e => setIdCol(e.target.value)} /></div>
                <div className="form-group"><label>First Name</label><input type="text" value={fnameCol} onChange={e => setFnameCol(e.target.value)} /></div>
                <div className="form-group"><label>Last Name</label><input type="text" value={lnameCol} onChange={e => setLnameCol(e.target.value)} /></div>
                <div className="form-group"><label>Type (C/D/R)</label><input type="text" value={typeCol} onChange={e => setTypeCol(e.target.value)} /></div>
                <div className="form-group"><label>Amount</label><input type="text" value={amountCol} onChange={e => setAmountCol(e.target.value)} /></div>
                <div className="form-group"><label>Date</label><input type="text" value={dateCol} onChange={e => setDateCol(e.target.value)} /></div>
                <div className="form-group"><label>Term</label><input type="text" value={termCol} onChange={e => setTermCol(e.target.value)} /></div>
                <div className="form-group"><label>Year</label><input type="text" value={yearCol} onChange={e => setYearCol(e.target.value)} /></div>
              </div>
            </details>
          </div>

          <button type="submit" disabled={loading} className="btn-primary btn-lg btn-block">
            {loading ? <span className="spinner-small" /> : <RefreshCw size={18} />}
            Initialize Smart Reconciliation Engine
          </button>
        </form>

        {result && (
          <div className="stack-lg animate-fade-in">
            <div className="kpi-grid" style={{ marginBottom: 0 }}>
              <div className="stat-card">
                <div className="stat-label"><span className="kpi-dot emerald" />Clean Matches</div>
                <div className="stat-value numeric text-success">{result.matched.length}</div>
              </div>
              <div className="stat-card">
                <div className="stat-label"><span className="kpi-dot amber" />Mismatched Students</div>
                <div className="stat-value numeric text-warning">{result.mismatched.length}</div>
              </div>
              <div className="stat-card">
                <div className="stat-label"><span className="kpi-dot rose" />Missing in Local</div>
                <div className="stat-value numeric text-danger">{result.missing_local.length}</div>
              </div>
              <div className="stat-card">
                <div className="stat-label"><span className="kpi-dot teal" />Missing in External</div>
                <div className="stat-value numeric text-primary">{result.missing_ext.length}</div>
              </div>
            </div>

            {result.mismatched.length > 0 && (
              <div className="ledger-sheet">
                <div className="ledger-telemetry">
                  <div className="telemetry-metrics">
                    <div className="telemetry-metric">
                      <span className="telemetry-label"><AlertTriangle size={12} style={{ verticalAlign: '-2px', marginRight: 4 }} />Exception Ledger</span>
                      <span className="telemetry-value">Mismatched Balances</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Students</span>
                      <span className="telemetry-value numeric">{result.mismatched.length}</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Abs Discrepancy Sum</span>
                      <span className="telemetry-value numeric text-danger">
                        {result.mismatched.reduce((s, m) => s + Math.abs(m.discrepancy), 0).toLocaleString()} {activeCurrency}
                      </span>
                    </div>
                  </div>
                </div>
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Student ID</th>
                        <th>Name</th>
                        <th className="num-col">PowerCampus Bal</th>
                        <th className="num-col">Local Bal</th>
                        <th className="num-col">Discrepancy ({activeCurrency})</th>
                        <th>Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {result.mismatched.map((m, idx) => (
                        <tr key={idx} className={selectedAuditId === m.student_id ? 'recon-selected-row' : ''}>
                          <td className="numeric">{m.student_id}</td>
                          <td>{m.name} {m.is_disputed ? <ShieldAlert size={14} className="text-danger" style={{ verticalAlign: 'middle' }} /> : ''}</td>
                          <td className="num-col numeric">{m.pc_balance.toLocaleString()}</td>
                          <td className="num-col numeric">{m.loc_balance.toLocaleString()}</td>
                          <td className="num-col numeric text-danger" style={{ fontWeight: 700 }}>
                            {m.discrepancy > 0 ? '+' : ''}{m.discrepancy.toLocaleString()}
                          </td>
                          <td>
                            <button
                              type="button"
                              className="btn-secondary btn-sm"
                              onClick={() => { setSelectedAuditId(m.student_id); setSimActive(false); }}
                            >
                              <FileSearch size={13} /> Audit
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                {renderInspector()}
              </div>
            )}

            {result.missing_local.length > 0 && (
              <div className="ledger-sheet">
                <div className="ledger-telemetry">
                  <div className="telemetry-metrics">
                    <div className="telemetry-metric">
                      <span className="telemetry-label"><AlertCircle size={12} style={{ verticalAlign: '-2px', marginRight: 4 }} />External Only</span>
                      <span className="telemetry-value">Missing in Local A/R</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Students</span>
                      <span className="telemetry-value numeric">{result.missing_local.length}</span>
                    </div>
                    <div className="telemetry-metric">
                      <span className="telemetry-label">Ext Balance Sum</span>
                      <span className="telemetry-value numeric">
                        {result.missing_local.reduce((s, m) => s + m.pc_balance, 0).toLocaleString()} EGP
                      </span>
                    </div>
                  </div>
                </div>
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Student ID</th>
                        <th>Name</th>
                        <th className="num-col">Ext Charges</th>
                        <th className="num-col">Ext Payments</th>
                        <th className="num-col">Ext Balance</th>
                      </tr>
                    </thead>
                    <tbody>
                      {result.missing_local.map((m, idx) => (
                        <tr key={idx}>
                          <td className="numeric">{m.student_id}</td>
                          <td>{m.name}</td>
                          <td className="num-col numeric">{m.pc_charges.toLocaleString()}</td>
                          <td className="num-col numeric">{m.pc_payments.toLocaleString()}</td>
                          <td className="num-col numeric">{m.pc_balance.toLocaleString()}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
