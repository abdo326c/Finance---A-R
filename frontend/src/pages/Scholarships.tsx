import React, { useState, useEffect, useCallback } from 'react';
import axios from 'axios';
import { useSearchParams } from 'react-router-dom';
import { GraduationCap, Search, Plus, RefreshCw, Download, AlertTriangle, Info, Save, XCircle, Upload, Copy } from 'lucide-react';
import './Scholarships.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';
import StudentAutocomplete from '../components/StudentAutocomplete';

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
      <header className="page-header">
        <h1 className="page-title"><GraduationCap size={28} /> Student Scholarships Management</h1>
        <p className="page-subtitle">Assign scholarships, manage student coverage limits, and synchronize past discounts.</p>
      </header>

      <div className="tabs-container">
        <button className={`tab-btn ${activeTab === 'manage' ? 'active' : ''}`} onClick={() => setActiveTab('manage')}>Search & Manage</button>
        {canEdit && (
          <>
            <button className={`tab-btn ${activeTab === 'assign' ? 'active' : ''}`} onClick={() => setActiveTab('assign')}>Assign Scholarship</button>
            <button className={`tab-btn ${activeTab === 'bulk' ? 'active' : ''}`} onClick={() => setActiveTab('bulk')}>Bulk Upload</button>
          </>
        )}
        <button className={`tab-btn ${activeTab === 'tools' ? 'active' : ''}`} onClick={() => setActiveTab('tools')}>Tools & Reports</button>
      </div>

      <div className="tab-content glass-panel">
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
  const [term, setTerm] = useState(lookups?.terms[0] || 'Spring');
  const [year, setYear] = useState<number>(lookups?.years[0] || new Date().getFullYear());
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

  useEffect(() => {
    const delayDebounceFn = setTimeout(() => {
      if (studentId.length >= 3 && term && year) {
        void executeSearch();
      } else if (!studentId && searched) {
        setScholarships([]);
        setSearched(false);
      }
    }, 400);
    return () => clearTimeout(delayDebounceFn);
  }, [studentId, term, year, searched, executeSearch]);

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
    <div className="manage-tab">
      <form className="search-bar" onSubmit={handleSearchSubmit}>
        <div className="form-group flex-1">
          <StudentAutocomplete
            value={studentId}
            onChange={setStudentId}
            placeholder="Student ID or Name..."
            required
          />
        </div>
        <div className="form-group flex-1">
          <select value={term} onChange={e => setTerm(e.target.value)} required>
            {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
          </select>
        </div>
        <div className="form-group flex-1">
          <input type="number" placeholder="Year" value={year} onChange={e => setYear(Number(e.target.value))} required />
        </div>
        <button id="search-btn" type="submit" className="btn-primary"><Search size={18} /> Load</button>
      </form>

      {loading && <div className="spinner-large mt-4"></div>}

      {!loading && searched && (
        <div className="sch-results animate-fade-in mt-4">
          {scholarships.length === 0 ? (
            <div className="empty-state-small">No scholarships found for this term.</div>
          ) : (
            <>
              {/* Gauge */}
              <div className="gauge-container mb-4">
                <h4 style={{ display: 'flex', alignItems: 'center', gap: '8px' }}><GraduationCap size={18} /> Scholarship Stacking Gauge</h4>
                <div className="progress-bg">
                  <div 
                    className={`progress-fill ${totalActivePct > 100 ? 'bg-danger' : 'bg-success'}`} 
                    style={{ width: `${Math.min(totalActivePct, 100)}%` }}
                  ></div>
                </div>
                {totalActivePct <= 100 ? (
                  <p className="gauge-text">Combined active scholarships cover <strong>{totalActivePct}%</strong> of tuition. Student pays {100 - totalActivePct}%.</p>
                ) : (
                  <p className="gauge-text text-danger" style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                    <AlertTriangle size={16} /> <strong>Capping Alert:</strong> Combined active scholarships ({totalActivePct}%) exceed the 100% cap. Excess will be capped at 100% during invoice runs.
                  </p>
                )}
              </div>

              {/* List */}
              <div className="sch-list">
                {scholarships.map(sch => (
                  <div key={sch.id} className="sch-item">
                    <div className="sch-item-header">
                      <div>
                        <span className="sch-name">{sch.scholarship_name}</span>
                        <span className="sch-pct">{sch.percentage}%</span>
                      </div>
                      <span className={`status-badge ${sch.is_active ? 'active' : 'inactive'}`}>
                        {sch.is_active ? 'Active' : 'Inactive'}
                      </span>
                    </div>
                    <div className="sch-item-body">
                      {editingId === sch.id ? (
                        <div className="edit-note-form">
                          <input type="text" value={editNote} onChange={e => setEditNote(e.target.value)} placeholder="Internal Note (Hidden from PDF)" />
                          <button className="btn-icon text-success" onClick={() => handleSaveNote(sch)}><Save size={18} /></button>
                          <button className="btn-icon" onClick={() => setEditingId(null)}><XCircle size={18} /></button>
                        </div>
                      ) : (
                        <div className="note-display">
                          {sch.internal_note ? (
                            <span className="note-text"><Info size={14} /> Note: {sch.internal_note}</span>
                          ) : (
                            <span className="note-empty">No internal note</span>
                          )}
                          {canEdit && (
                            <button className="btn-link" onClick={() => { setEditingId(sch.id); setEditNote(sch.internal_note || ''); }}>Edit Note</button>
                          )}
                        </div>
                      )}
                      
                      {canEdit && (
                        <div className="sch-item-actions">
                          {sch.is_active ? (
                            <button className="btn-secondary text-danger" onClick={() => handleToggleActive(sch, false)}>Deactivate</button>
                          ) : (
                            <button className="btn-primary" onClick={() => handleToggleActive(sch, true)}>Activate</button>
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
  const [term, setTerm] = useState(lookups?.terms[0] || 'Spring');
  const [year, setYear] = useState<number>(lookups?.years[0] || new Date().getFullYear());
  const [schType, setSchType] = useState('');
  const [percentage, setPercentage] = useState<number>(0);
  const [note, setNote] = useState('');
  const [siblingId, setSiblingId] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const schTypes = lookups?.scholarships ? Object.keys(lookups.scholarships) : [];

  const handleAssign = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!studentId || !schType || !percentage || !lookups) return;

    setSubmitting(true);
    try {
      await api.post('/api/scholarships', {
        student_id: Number(studentId),
        scholarship_type_id: lookups.scholarships[schType],
        percentage: Number(percentage),
        term,
        academic_year: year,
        internal_note: note,
        sibling_id: siblingId ? Number(siblingId) : null
      });
      showFlash('Scholarship assigned successfully!', 'success');
      setStudentId('');
      setPercentage(0);
      setNote('');
      setSiblingId('');
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Failed to assign scholarship'), 'error');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="assign-tab">
      <form className="assign-form" onSubmit={handleAssign}>
        <div className="form-row">
          <div className="form-group">
            <label>Student (ID or Name)</label>
            <StudentAutocomplete value={studentId} onChange={setStudentId} placeholder="Search ID or name..." required />
          </div>
          <div className="form-group">
            <label>Term</label>
            <select value={term} onChange={e => setTerm(e.target.value)}>
              {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="form-group">
            <label>Year</label>
            <input type="number" required value={year} onChange={e => setYear(Number(e.target.value))} />
          </div>
        </div>
        
        <div className="form-row">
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
          <div className="form-group mb-4">
            <label className="text-warning" style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
              <AlertTriangle size={15} /> Sibling ID (Required)
            </label>
            <input type="number" required placeholder="e.g. 25100999" value={siblingId} onChange={e => setSiblingId(e.target.value)} />
          </div>
        )}

        <div className="form-group mb-4">
          <label>Internal Note (Hidden from PDF)</label>
          <input type="text" placeholder="e.g. Approved by Dean on May 2026" value={note} onChange={e => setNote(e.target.value)} />
        </div>

        <button type="submit" className="btn-primary w-100" disabled={submitting}>
          {submitting ? <div className="spinner-small"></div> : <Plus size={18} />} Assign Scholarship
        </button>
      </form>
    </div>
  );
}

// -----------------------------------------------------------------------------
// TOOLS TAB
// -----------------------------------------------------------------------------
function ToolsTab({ lookups, canEdit = false, showFlash }: TabProps) {
  const [term, setTerm] = useState(lookups?.terms[0] || 'Spring');
  const [year, setYear] = useState<number>(lookups?.years[0] || new Date().getFullYear());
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
    <div className="tools-tab">
      <div className="tools-grid">
        <div className="tool-card">
          <div className="tool-header">
            <h3><RefreshCw size={20} /> Sync & Recalculate</h3>
          </div>
          <div className="tool-body">
            <p>Scan a specific term and apply any missing retroactive discounts for currently active scholarships.</p>
            <div className="form-row mt-3">
              <div className="form-group flex-1">
                <select value={term} onChange={e => setTerm(e.target.value)}>
                  {lookups?.terms?.map((t: string) => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group flex-1">
                <input type="number" value={year} onChange={e => setYear(Number(e.target.value))} />
              </div>
            </div>
            <button className="btn-primary w-100 mt-3" onClick={handleSync} disabled={syncing || !canEdit}>
              {syncing ? <div className="spinner-small"></div> : (canEdit ? 'Run Sync' : 'Read-Only Access')}
            </button>
          </div>
        </div>

        <div className="tool-card">
          <div className="tool-header">
            <h3><Download size={20} /> Scholarships Report</h3>
          </div>
          <div className="tool-body">
            <p>Generate a comprehensive CSV report comparing configured scholarship percentages against actual billed tuition and discounts.</p>
            <button className="btn-secondary w-100 mt-4" onClick={handleReport} disabled={downloading}>
              {downloading ? <div className="spinner-small"></div> : 'Generate Report'}
            </button>
          </div>
        </div>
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
    <div className="tools-tab">
      <div className="tools-grid">
        <div className="tool-card">
          <div className="tool-header">
            <h3><Upload size={20} /> Bulk Scholarships Import</h3>
          </div>
          <div className="tool-body bulk-upload-area">
            <p>Upload an Excel file to assign bulk scholarships. Make sure to use the exact scholarship names listed below.</p>
            <button className="download-template-btn" onClick={handleDownloadTemplate}>
              <Download size={18} /> Download Template
            </button>
            <form onSubmit={handleUpload}>
              <label className={`upload-btn-styled ${file ? 'file-selected' : ''} w-100 mb-3`}>
                <input type="file" accept=".xlsx" onChange={(e) => setFile(e.target.files?.[0] || null)} className="hidden-file-input" />
                <Upload size={24} />
                <span>{file ? file.name : "Choose an Excel file (.xlsx)"}</span>
              </label>
              <button type="submit" className="process-upload-btn" disabled={uploading || !file}>
                {uploading ? <div className="spinner-small"></div> : 'Process Bulk Upload'}
              </button>
            </form>
          </div>
          {result && (
            <div className="tool-body bulk-results-section animate-fade-in" style={{marginTop: '15px', borderTop: '1px solid var(--border-color)', paddingTop: '15px'}}>
              <h4 style={{marginBottom: '10px'}}>Batch Results (ID: {result.batch_id})</h4>
              <div style={{display: 'flex', gap: '15px', marginBottom: '15px'}}>
                <div style={{flex: 1, background: 'rgba(39, 174, 96, 0.1)', color: '#27ae60', padding: '10px', borderRadius: '8px', textAlign: 'center'}}>
                  <div style={{fontSize: '24px', fontWeight: 'bold'}}>{result.success_count}</div>
                  <div style={{fontSize: '12px', textTransform: 'uppercase'}}>Successful</div>
                </div>
                <div style={{flex: 1, background: 'rgba(231, 76, 60, 0.1)', color: '#e74c3c', padding: '10px', borderRadius: '8px', textAlign: 'center'}}>
                  <div style={{fontSize: '24px', fontWeight: 'bold'}}>{result.failed_count}</div>
                  <div style={{fontSize: '12px', textTransform: 'uppercase'}}>Failed</div>
                </div>
              </div>

              {result.failed_count > 0 && result.failed_rows && (
                <div className="failed-rows-container">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px', gap: '10px', flexWrap: 'wrap' }}>
                    <h5 style={{color: '#e74c3c', margin: 0}}><AlertTriangle size={14} style={{verticalAlign: 'middle'}}/> Failed Rows Details</h5>
                    <button
                      type="button"
                      className="btn-secondary"
                      onClick={() => downloadRowsAsExcel(result.failed_rows || [], `Failed_Scholarships_${result.batch_id}.xlsx`)}
                    >
                      <Download size={15} /> Download Failed Rows (.xlsx)
                    </button>
                  </div>
                  <div className="table-responsive" style={{maxHeight: '300px', overflowY: 'auto'}}>
                    <table className="data-table" style={{fontSize: '13px'}}>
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
                              <td style={{fontFamily: 'monospace', maxWidth: '300px', overflowX: 'auto', whiteSpace: 'nowrap'}}>{JSON.stringify(rowData)}</td>
                              <td style={{color: '#e74c3c', fontWeight: '500'}}>{String(err ?? '')}</td>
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

        <div className="tool-card" style={{ gridRow: 'span 2' }}>
          <div className="tool-header">
            <h3><Info size={20} /> Valid Scholarship Names</h3>
          </div>
          <div className="tool-body">
            <p style={{marginBottom: '10px'}}>Click any name below to copy it exactly as it must appear in your Excel file.</p>
            <div style={{maxHeight: '300px', overflowY: 'auto', background: 'var(--bg-card)', padding: '10px', borderRadius: '8px', border: '1px solid var(--border-color)'}}>
              {lookups?.scholarships ? Object.keys(lookups.scholarships).map(name => (
                <div key={name} style={{display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '8px', borderBottom: '1px solid var(--border-color)'}}>
                  <span style={{fontWeight: '500', fontSize: '13px'}}>{name}</span>
                  <button onClick={() => copyToClipboard(name)} className="btn-icon" title="Copy to clipboard">
                    <Copy size={16} />
                  </button>
                </div>
              )) : <p>No scholarships found.</p>}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
