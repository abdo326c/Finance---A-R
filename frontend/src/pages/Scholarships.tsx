import React, { useState, useEffect, useCallback, useRef } from 'react';
import axios from 'axios';
import { useSearchParams } from 'react-router-dom';
import { GraduationCap, Search, Plus, RefreshCw, Download, AlertTriangle, Info, Save, XCircle, Upload, Copy, Paperclip, X } from 'lucide-react';
import './Scholarships.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';
import { ATTACHMENT_ACCEPT, formatAttachmentBytes, uploadStudentAttachment, validateAttachmentFile } from '../utils/attachments';
import StudentAutocomplete from '../components/StudentAutocomplete';
import PageHeader from '../components/PageHeader';

interface Scholarship {
  id: number;
  student_id: number;
  scholarship_type_id: number;
  scholarship_name: string;
  percentage: number;
  term: string;
  academic_year: number;
  is_active: boolean;
  internal_note: string | null;
}

interface LookupData {
  years: number[];
  terms: string[];
  scholarships: Record<string, number>;
  active_term?: string;
  active_tx_year?: number;
}

interface BulkUploadResult {
  batch_id: string;
  success_count: number;
  failed_count: number;
  failed_rows?: Array<Record<string, unknown>>;
}

interface TabProps {
  lookups: LookupData | null;
  showFlash: (msg: string, type: 'success' | 'error') => void;
  canEdit?: boolean;
  initialSid?: string;
}

export default function Scholarships() {
  const [searchParams] = useSearchParams();
  const initialSid = searchParams.get('sid') || '';
  const { lookups } = useLookups();
  const { toast } = useToast();
  const canEdit = isEditorOrAdmin();

  const [activeTab, setActiveTab] = useState<'manage'|'assign'|'bulk'|'tools'>('manage');

  const showFlash = useCallback((msg: string, type: 'success'|'error') => {
    if (type === 'error') toast.error(msg);
    else toast.success(msg);
  }, [toast]);

  return (
    <div className="page-container">
      <PageHeader
        title="Scholarships Management"
        subtitle="Assign scholarships, manage student coverage limits, and synchronize past discounts."
      />

      <div className="tabs">
        <button type="button" className={`tab-btn ${activeTab === 'manage' ? 'active' : ''}`} onClick={() => setActiveTab('manage')}>Search &amp; Manage</button>
        {canEdit && (
          <>
            <button type="button" className={`tab-btn ${activeTab === 'assign' ? 'active' : ''}`} onClick={() => setActiveTab('assign')}>Assign Scholarship</button>
            <button type="button" className={`tab-btn ${activeTab === 'bulk' ? 'active' : ''}`} onClick={() => setActiveTab('bulk')}>Bulk Upload</button>
          </>
        )}
        <button type="button" className={`tab-btn ${activeTab === 'tools' ? 'active' : ''}`} onClick={() => setActiveTab('tools')}>Tools &amp; Reports</button>
      </div>

      <div className="card">
        {activeTab === 'manage' && <ManageTab lookups={lookups} canEdit={canEdit} initialSid={initialSid} showFlash={showFlash} />}
        {activeTab === 'assign' && canEdit && <AssignTab lookups={lookups} initialSid={initialSid} showFlash={showFlash} />}
        {activeTab === 'bulk' && canEdit && <BulkUploadTab lookups={lookups} showFlash={showFlash} />}
        {activeTab === 'tools' && <ToolsTab lookups={lookups} canEdit={canEdit} showFlash={showFlash} />}
      </div>
    </div>
  );
}

// -----------------------------------------------------------------------------
// MANAGE TAB
// -----------------------------------------------------------------------------
function ManageTab({ lookups, canEdit = false, initialSid = '', showFlash }: TabProps) {
  const { confirm } = useToast();
  const [studentId, setStudentId] = useState(initialSid);
  const [termSelection, setTermSelection] = useState<string | null>(null);
  const [yearSelection, setYearSelection] = useState<number | null>(null);
  const term = termSelection ?? (lookups?.active_term || lookups?.terms[0] || 'Spring');
  const year = yearSelection ?? (lookups?.active_tx_year || lookups?.years[0] || new Date().getFullYear());
  const [scholarships, setScholarships] = useState<Scholarship[]>([]);
  const [loading, setLoading] = useState(false);
  const [searched, setSearched] = useState(false);

  // Edit Note State
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editNote, setEditNote] = useState('');

  const executeSearch = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.get<Scholarship[]>(`/api/scholarships/student/${studentId}`, {
        params: { term, year },
      });
      setScholarships(res.data);
      setSearched(true);
    } catch {
      showFlash('Failed to fetch scholarships', 'error');
    } finally {
      setLoading(false);
    }
  }, [studentId, term, year, showFlash]);

  // Auto-search once a whole student ID (6+ digits) is entered. `searched` is read
  // without being a dependency, so the first result doesn't trigger a second search.
  const searchedRef = useRef(searched);
  useEffect(() => {
    searchedRef.current = searched;
  }, [searched]);
  useEffect(() => {
    const delayDebounceFn = setTimeout(() => {
      if (/^\d{6,}$/.test(studentId.trim()) && term && year) {
        void executeSearch();
      } else if (!studentId && searchedRef.current) {
        setScholarships([]);
        setSearched(false);
      }
    }, 400);
    return () => clearTimeout(delayDebounceFn);
  }, [studentId, term, year, executeSearch]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (studentId && term && year) {
      void executeSearch();
    }
  };

  const handleToggleActive = async (sch: Scholarship, newStatus: boolean, reversePast: boolean = false) => {
    if (reversePast) {
      const ok = await confirm({
        title: 'Reverse Past Discounts?',
        message: `Are you sure you want to stop and REVERSE past discounts for ${sch.scholarship_name}?`,
        confirmLabel: 'Stop & Reverse',
        variant: 'danger',
      });
      if (!ok) return;
    }
    try {
      await api.put(`/api/scholarships/${sch.id}`, {
        is_active: newStatus,
        reverse_past: reversePast
      });
      showFlash(`Scholarship ${newStatus ? 'activated' : 'stopped'} successfully`, 'success');
      void executeSearch();
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Failed to update scholarship'), 'error');
    }
  };

  const handleSaveNote = async (sch: Scholarship) => {
    try {
      await api.put(`/api/scholarships/${sch.id}`, {
        internal_note: editNote
      });
      showFlash('Internal note updated', 'success');
      setEditingId(null);
      void executeSearch();
    } catch {
      showFlash('Failed to save note', 'error');
    }
  };

  const totalActivePct = scholarships.filter(s => s.is_active).reduce((sum, s) => sum + s.percentage, 0);

  return (
    <div className="stack-lg">
      <form className="filter-bar" onSubmit={handleSearchSubmit}>
        <div className="form-group">
          <label>Student (ID or Name)</label>
          <StudentAutocomplete
            value={studentId}
            onChange={setStudentId}
            placeholder="Student ID or Name..."
            required
          />
        </div>
        <div className="form-group">
          <label>Term</label>
          <select value={term} onChange={e => setTermSelection(e.target.value)} required>
            {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
          </select>
        </div>
        <div className="form-group" style={{ maxWidth: '140px' }}>
          <label>Year</label>
          <input type="number" placeholder="Year" value={year} onChange={e => setYearSelection(Number(e.target.value))} required />
        </div>
        <button id="search-btn" type="submit" className="btn-primary">
          <Search size={16} /> Load
        </button>
      </form>

      {loading && (
        <div className="empty-state">
          <div className="spinner-large" />
          <p>Loading student scholarships...</p>
        </div>
      )}

      {!loading && searched && (
        <div className="stack-md animate-fade-in">
          {scholarships.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-icon"><GraduationCap size={20} /></div>
              <h3>No Scholarships Found</h3>
              <p>No scholarships found for this student in {term} {year}.</p>
            </div>
          ) : (
            <>
              <div className="card">
                <h4 className="card-title"><GraduationCap size={17} /> Scholarship Stacking Gauge</h4>
                <div className="sch-progress-bg">
                  <div
                    className={`sch-progress-fill ${totalActivePct > 100 ? 'is-over' : 'is-ok'}`}
                    style={{ width: `${Math.min(totalActivePct, 100)}%` }}
                  />
                </div>
                {totalActivePct <= 100 ? (
                  <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
                    Combined active scholarships cover <strong>{totalActivePct}%</strong> of tuition. Student pays {100 - totalActivePct}%.
                  </p>
                ) : (
                  <div className="alert alert-danger" style={{ margin: '8px 0 0' }}>
                    <div className="alert-body">
                      <AlertTriangle size={16} />
                      <span><strong>Capping Alert:</strong> Combined active scholarships ({totalActivePct}%) exceed the 100% cap. Excess will be capped at 100% during invoice runs.</span>
                    </div>
                  </div>
                )}
              </div>

              <div className="stack-md">
                {scholarships.map(sch => (
                  <div key={sch.id} className="sch-item">
                    <div className="sch-item-header">
                      <div>
                        <span className="sch-name">{sch.scholarship_name}</span>
                        <span className="sch-pct">{sch.percentage}%</span>
                      </div>
                      <span className={`badge ${sch.is_active ? 'badge-active' : 'badge-inactive'}`}>
                        {sch.is_active ? 'Active' : 'Inactive'}
                      </span>
                    </div>
                    <div className="sch-item-body">
                      {editingId === sch.id ? (
                        <div className="sch-edit-note">
                          <input type="text" value={editNote} onChange={e => setEditNote(e.target.value)} placeholder="Internal Note (Hidden from PDF)" />
                          <button type="button" className="btn-icon text-success" onClick={() => handleSaveNote(sch)} title="Save"><Save size={16} /></button>
                          <button type="button" className="btn-icon" onClick={() => setEditingId(null)} title="Cancel"><XCircle size={16} /></button>
                        </div>
                      ) : (
                        <div className="sch-note-row">
                          {sch.internal_note ? (
                            <span className="row-gap text-muted" style={{ fontSize: '0.85rem' }}><Info size={14} /> Note: {sch.internal_note}</span>
                          ) : (
                            <span className="text-muted" style={{ fontSize: '0.85rem', fontStyle: 'italic' }}>No internal note</span>
                          )}
                          {canEdit && (
                            <button type="button" className="btn-ghost btn-sm" onClick={() => { setEditingId(sch.id); setEditNote(sch.internal_note || ''); }}>
                              Edit Note
                            </button>
                          )}
                        </div>
                      )}

                      {canEdit && (
                        <div className="row-gap">
                          {sch.is_active ? (
                            <button type="button" className="btn-danger btn-sm" onClick={() => handleToggleActive(sch, false)}>Deactivate</button>
                          ) : (
                            <button type="button" className="btn-primary btn-sm" onClick={() => handleToggleActive(sch, true)}>Activate</button>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

// -----------------------------------------------------------------------------
// ASSIGN TAB
// -----------------------------------------------------------------------------
function AssignTab({ lookups, initialSid = '', showFlash }: TabProps) {
  const [studentId, setStudentId] = useState(initialSid);
  const [termSelection, setTermSelection] = useState<string | null>(null);
  const [yearSelection, setYearSelection] = useState<number | null>(null);
  const term = termSelection ?? (lookups?.active_term || lookups?.terms[0] || 'Spring');
  const year = yearSelection ?? (lookups?.active_tx_year || lookups?.years[0] || new Date().getFullYear());
  const [schType, setSchType] = useState('');
  const [percentage, setPercentage] = useState<number>(0);
  const [note, setNote] = useState('');
  const [siblingId, setSiblingId] = useState('');
  const [memoFile, setMemoFile] = useState<File | null>(null);
  const memoInputRef = useRef<HTMLInputElement | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const schTypes = lookups?.scholarships ? Object.keys(lookups.scholarships) : [];

  const handleAssign = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!studentId || !schType || !percentage || !lookups) return;

    setSubmitting(true);
    try {
      const res = await api.post<{ message: string; reference_no?: string | null }>('/api/scholarships', {
        student_id: Number(studentId),
        scholarship_type_id: lookups.scholarships[schType],
        percentage: Number(percentage),
        term,
        academic_year: year,
        internal_note: note,
        sibling_id: siblingId ? Number(siblingId) : null
      });
      if (memoFile) {
        const memoNote = `${schType} (${percentage}%) — ${term} ${year}${note.trim() ? ` · ${note.trim()}` : ''}`;
        try {
          await uploadStudentAttachment({
            studentId,
            file: memoFile,
            category: 'Scholarship',
            referenceNo: res.data?.reference_no,
            notes: memoNote,
          });
          showFlash('Scholarship assigned and memo attached!', 'success');
        } catch (attErr: unknown) {
          showFlash(`Scholarship assigned, but memo upload failed: ${getApiErrorMessage(attErr, 'Upload error')}`, 'error');
        }
      } else {
        showFlash('Scholarship assigned successfully!', 'success');
      }
      setStudentId('');
      setPercentage(0);
      setNote('');
      setSiblingId('');
      setMemoFile(null);
      if (memoInputRef.current) memoInputRef.current.value = '';
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Failed to assign scholarship'), 'error');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="sch-assign-wrap">
      <form className="stack-md" onSubmit={handleAssign}>
        <div className="form-grid cols-3">
          <div className="form-group">
            <label>Student (ID or Name)</label>
            <StudentAutocomplete value={studentId} onChange={setStudentId} placeholder="Search ID or name..." required />
          </div>
          <div className="form-group">
            <label>Term</label>
            <select value={term} onChange={e => setTermSelection(e.target.value)}>
              {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="form-group">
            <label>Year</label>
            <input type="number" required value={year} onChange={e => setYearSelection(Number(e.target.value))} />
          </div>
        </div>

        <div className="form-grid cols-2">
          <div className="form-group">
            <label>Scholarship Type</label>
            <select required value={schType} onChange={e => setSchType(e.target.value)}>
              <option value="">-- Select Type --</option>
              {schTypes.map((t: string) => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="form-group">
            <label>Percentage (0-100)</label>
            <input type="number" required min="0" max="100" step="5" value={percentage} onChange={e => setPercentage(Number(e.target.value))} />
          </div>
        </div>

        {schType === 'SCH: Sibiling %' && (
          <div className="form-group">
            <label className="text-warning"><AlertTriangle size={13} style={{ verticalAlign: '-2px', marginRight: 4 }} />Sibling ID (Required)</label>
            <input type="number" required placeholder="e.g. 25100999" value={siblingId} onChange={e => setSiblingId(e.target.value)} />
          </div>
        )}

        <div className="form-group">
          <label>Internal Note (Hidden from PDF)</label>
          <input type="text" placeholder="e.g. Approved by Dean on May 2026" value={note} onChange={e => setNote(e.target.value)} />
        </div>

        <div className="form-group">
          <label htmlFor="sch-memo-file">Scholarship Memo / Attachment (Optional)</label>
          <div className="row-gap" style={{ alignItems: 'center', flexWrap: 'wrap' }}>
            <input
              ref={memoInputRef}
              id="sch-memo-file"
              type="file"
              accept={ATTACHMENT_ACCEPT}
              style={{ display: 'none' }}
              onChange={(e) => {
                const picked = e.target.files?.[0];
                if (!picked) return;
                const err = validateAttachmentFile(picked);
                if (err) {
                  showFlash(err, 'error');
                  e.target.value = '';
                  return;
                }
                setMemoFile(picked);
              }}
            />
            <button
              type="button"
              className="btn-secondary btn-sm"
              onClick={() => memoInputRef.current?.click()}
            >
              <Paperclip size={14} /> {memoFile ? 'Change Memo' : 'Attach Memo (PDF / Image)'}
            </button>
            {memoFile && (
              <span className="row-gap" style={{ gap: '6px', fontSize: '0.84rem' }}>
                <strong>{memoFile.name}</strong>
                <span className="text-muted numeric">({formatAttachmentBytes(memoFile.size)})</span>
                <button
                  type="button"
                  className="btn-icon"
                  title="Remove attachment"
                  onClick={() => {
                    setMemoFile(null);
                    if (memoInputRef.current) memoInputRef.current.value = '';
                  }}
                >
                  <X size={14} />
                </button>
              </span>
            )}
          </div>
        </div>

        <div className="form-actions">
          <button type="submit" className="btn-primary" disabled={submitting}>
            {submitting ? <span className="spinner-small" /> : <Plus size={16} />} Assign Scholarship
          </button>
        </div>
      </form>
    </div>
  );
}

// -----------------------------------------------------------------------------
// TOOLS TAB
// -----------------------------------------------------------------------------
function ToolsTab({ lookups, canEdit = false, showFlash }: TabProps) {
  const [termSelection, setTermSelection] = useState<string | null>(null);
  const [yearSelection, setYearSelection] = useState<number | null>(null);
  const term = termSelection ?? (lookups?.active_term || lookups?.terms[0] || 'Spring');
  const year = yearSelection ?? (lookups?.active_tx_year || lookups?.years[0] || new Date().getFullYear());
  const [syncing, setSyncing] = useState(false);
  const [downloading, setDownloading] = useState(false);

  const handleSync = async () => {
    setSyncing(true);
    try {
      const res = await api.post('/api/scholarships/sync', { term, year });
      showFlash(res.data.message, 'success');
    } catch {
      showFlash('Sync failed', 'error');
    } finally {
      setSyncing(false);
    }
  };

  const handleReport = async () => {
    setDownloading(true);
    try {
      const res = await api.get<Array<Record<string, unknown>>>('/api/scholarships/report/data');
      
      const data = res.data;
      if (!data || !data.length) {
        showFlash("No data found for report", "error");
        return;
      }
      
      const keys = Object.keys(data[0]);
      const csv = [
        keys.join(','),
        ...data.map((row) => keys.map(k => `"${String(row[k] ?? '').replace(/"/g, '""')}"`).join(','))
      ].join('\n');
      
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.setAttribute("href", url);
      link.setAttribute("download", `Scholarships_Report_${new Date().toISOString().split('T')[0]}.csv`);
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    } catch {
      showFlash('Failed to generate report', 'error');
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div className="sch-tools-grid">
      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><RefreshCw size={17} /> Sync &amp; Recalculate</h3>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Scan a specific term and apply any missing retroactive discounts for currently active scholarships.
        </p>
        <div className="form-grid cols-2">
          <div className="form-group">
            <label>Term</label>
            <select value={term} onChange={e => setTermSelection(e.target.value)}>
              {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="form-group">
            <label>Year</label>
            <input type="number" value={year} onChange={e => setYearSelection(Number(e.target.value))} />
          </div>
        </div>
        <button type="button" className="btn-primary btn-block" onClick={handleSync} disabled={syncing || !canEdit}>
          {syncing ? <span className="spinner-small" /> : (canEdit ? 'Run Sync' : 'Read-Only Access')}
        </button>
      </div>

      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Download size={17} /> Scholarships Report</h3>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Generate a comprehensive CSV report comparing configured scholarship percentages against actual billed tuition and discounts.
        </p>
        <button type="button" className="btn-secondary btn-block" onClick={handleReport} disabled={downloading}>
          {downloading ? <span className="spinner-small" /> : 'Generate Report'}
        </button>
      </div>
    </div>
  );
}

// -----------------------------------------------------------------------------
// BULK UPLOAD TAB
// -----------------------------------------------------------------------------
function BulkUploadTab({ lookups, showFlash }: TabProps) {
  const [uploading, setUploading] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState<BulkUploadResult | null>(null);

  const handleDownloadTemplate = async () => {
    try {
      const response = await api.get('/api/bulk/template/Bulk%20Scholarships', {
        responseType: 'blob'
      });
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Template_Bulk_Scholarships.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (err) {
      console.error(err);
      showFlash('Failed to download template.', 'error');
    }
  };

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file) return;

    setUploading(true);
    const formData = new FormData();
    formData.append('file', file);
    formData.append('b_type', 'Bulk Scholarships');

    try {
      const response = await api.post('/api/bulk/upload', formData);
      setResult(response.data);
      if (response.data.failed_count > 0) {
        showFlash(`Completed with ${response.data.failed_count} error(s). See report below.`, 'error');
      } else {
        showFlash(`Import successful! Assigned ${response.data.success_count} scholarship(s).`, 'success');
      }
      setFile(null);
    } catch (err: unknown) {
      let errMsg = 'An error occurred during upload.';
      if (axios.isAxiosError(err)) {
        const detail = (err.response?.data as { detail?: unknown } | undefined)?.detail;
        if (Array.isArray(detail)) {
          errMsg = detail.map((d: { msg?: string }) => d.msg ?? '').filter(Boolean).join(', ');
        } else if (typeof detail === 'string') {
          errMsg = detail;
        }
      }
      showFlash(errMsg, 'error');
    } finally {
      setUploading(false);
    }
  };

  const copyToClipboard = (text: string) => {
    navigator.clipboard.writeText(text);
    showFlash(`Copied '${text}' to clipboard!`, 'success');
  };

  return (
    <div className="sch-tools-grid">
      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Upload size={17} /> Bulk Scholarships Import</h3>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Upload an Excel file to assign bulk scholarships using the exact scholarship names listed on the right.
        </p>
        <button type="button" className="btn-secondary btn-block" onClick={handleDownloadTemplate}>
          <Download size={16} /> Download Template
        </button>

        <form onSubmit={handleUpload} className="stack-md">
          <label className={`dropzone ${file ? 'has-file' : ''}`}>
            <input type="file" accept=".xlsx" onChange={(e) => setFile(e.target.files?.[0] || null)} className="dropzone-input" />
            <Upload size={22} />
            <span className="dropzone-title">{file ? file.name : 'Choose an Excel file (.xlsx)'}</span>
            <span className="dropzone-sub">Click or drag spreadsheet here</span>
          </label>
          <button type="submit" className="btn-primary btn-block" disabled={uploading || !file}>
            {uploading ? <span className="spinner-small" /> : 'Process Bulk Upload'}
          </button>
        </form>

        {result && (
          <div className="stack-md animate-fade-in" style={{ borderTop: '1px solid var(--border-color)', paddingTop: '16px' }}>
            <h4 className="card-title">Batch Results (ID: {result.batch_id})</h4>
            <div className="kpi-grid kpi-grid-2" style={{ marginBottom: 0 }}>
              <div className="kpi-card">
                <span className="kpi-label">Successful</span>
                <div className="kpi-value text-success">{result.success_count}</div>
              </div>
              <div className="kpi-card">
                <span className="kpi-label">Failed</span>
                <div className={`kpi-value ${result.failed_count > 0 ? 'text-danger' : ''}`}>{result.failed_count}</div>
              </div>
            </div>

            {result.failed_count > 0 && result.failed_rows && (
              <div className="stack-sm">
                <div className="row-between">
                  <h5 className="text-danger row-gap" style={{ margin: 0 }}><AlertTriangle size={14} /> Failed Rows Details</h5>
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => downloadRowsAsExcel(result.failed_rows || [], `Failed_Scholarships_${result.batch_id}.xlsx`)}
                  >
                    <Download size={14} /> Download Failed Rows (.xlsx)
                  </button>
                </div>
                <div className="table-wrapper" style={{ maxHeight: '280px', overflowY: 'auto' }}>
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Row Data (JSON)</th>
                        <th>Error Reason</th>
                      </tr>
                    </thead>
                    <tbody>
                      {result.failed_rows.map((r, idx) => {
                        const { "Error Reason": err, ...rowData } = r;
                        return (
                          <tr key={idx}>
                            <td className="mono" style={{ maxWidth: '300px', overflowX: 'auto', whiteSpace: 'nowrap', fontSize: '0.78rem' }}>{JSON.stringify(rowData)}</td>
                            <td className="text-danger" style={{ fontWeight: 500 }}>{String(err ?? '')}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Info size={17} /> Valid Scholarship Names</h3>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Click any name below to copy it exactly as it must appear in your Excel file.
        </p>
        <div className="sch-names-list">
          {lookups?.scholarships ? Object.keys(lookups.scholarships).map(name => (
            <div key={name} className="sch-name-row">
              <span style={{ fontWeight: 500 }}>{name}</span>
              <button type="button" onClick={() => copyToClipboard(name)} className="btn-icon" title="Copy to clipboard">
                <Copy size={15} />
              </button>
            </div>
          )) : <p className="text-muted" style={{ padding: '12px' }}>No scholarships found.</p>}
        </div>
      </div>
    </div>
  );
}
