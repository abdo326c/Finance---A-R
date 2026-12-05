import React, { useState, useEffect, useCallback } from 'react';
import { FileText, Download, Trash2, Eye, Upload, DollarSign, Copy, RefreshCw, Plus, Save, CheckCircle } from 'lucide-react';
import './Policies.css';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { useLookups } from '../context/useLookups';
import { isAdmin as checkIsAdmin, isEditorOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

interface PolicyDoc {
  id: number;
  title: string;
  academic_year: string;
  file_name: string;
  uploaded_by: string;
  uploaded_at: string;
}

interface PricingRow {
  id: number;
  academic_year: string;
  college: string;
  level: string;
  price_per_hr: number;
  notes: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

interface PricingResponse {
  academic_year: string;
  active_academic_year: string;
  active_term: string;
  active_tx_year: number;
  colleges: string[];
  levels: string[];
  policies: PricingRow[];
}

interface RecalcResult {
  message: string;
  batch_id: string | null;
  students_scanned: number;
  recalculated_count: number;
  scholarship_adjustments_count: number;
  skipped_missing_rate: number;
}

interface DraftCollegeRate {
  ug: string;
  pg: string;
  notes: string;
  updatedAt: string | null;
  updatedBy: string | null;
}

export default function Policies() {
  const { toast, confirm } = useToast();
  const { lookups } = useLookups();
  const [activeTab, setActiveTab] = useState<'pricing' | 'documents'>('pricing');
  const [docs, setDocs] = useState<PolicyDoc[]>([]);
  const [years, setYears] = useState<string[]>([]);
  const [selectedYear, setSelectedYear] = useState<string>('');
  const [loading, setLoading] = useState(true);
  const [reloadCount, setReloadCount] = useState(0);
  const [isAdmin] = useState(() => checkIsAdmin());
  const [canEdit] = useState(() => isEditorOrAdmin());

  const [viewingDoc, setViewingDoc] = useState<PolicyDoc | null>(null);

  // Upload state
  const [uploadTitle, setUploadTitle] = useState('');
  const [uploadYear, setUploadYear] = useState('');
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);

  useEffect(() => {
    let active = true;
    const fetchYears = async () => {
      try {
        const res = await api.get<string[]>('/api/policies/years');
        if (!active) return;
        const fetchedYears = res.data.length ? res.data : ["2024/2025"];
        setYears(fetchedYears);
        setSelectedYear(fetchedYears[0]);
      } catch (err) {
        console.error(err);
        if (!active) return;
        setYears(["2024/2025"]);
        setSelectedYear("2024/2025");
      }
    };
    void fetchYears();
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!selectedYear) return;
    let active = true;
    const loadDocs = async () => {
      try {
        const res = await api.get<PolicyDoc[]>('/api/policies', {
          params: { academic_year: selectedYear },
        });
        if (active) setDocs(res.data);
      } catch (err) {
        console.error(err);
        if (active) setDocs([]);
      } finally {
        if (active) setLoading(false);
      }
    };
    void loadDocs();
    return () => { active = false; };
  }, [selectedYear, reloadCount]);

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!uploadTitle || !uploadYear || !uploadFile) return;

    setUploading(true);
    const formData = new FormData();
    formData.append('title', uploadTitle);
    formData.append('academic_year', uploadYear);
    formData.append('file', uploadFile);

    try {
      await api.post('/api/policies/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      toast.success('Document uploaded successfully!');
      setUploadTitle('');
      setUploadFile(null);
      if (!years.includes(uploadYear)) {
        setYears(prev => [...prev, uploadYear].sort().reverse());
      }
      if (selectedYear === uploadYear) {
        setLoading(true);
        setReloadCount(c => c + 1);
      } else {
        setLoading(true);
        setSelectedYear(uploadYear);
      }
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Upload failed.'));
    } finally {
      setUploading(false);
    }
  };

  const handleDelete = async (doc: PolicyDoc) => {
    const ok = await confirm({
      title: 'Delete Document?',
      message: `Are you sure you want to delete '${doc.title}'?`,
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/policies/${doc.id}`);
      setDocs(prev => prev.filter(d => d.id !== doc.id));
      if (viewingDoc?.id === doc.id) setViewingDoc(null);
      toast.success('Document deleted.');
    } catch {
      toast.error("Failed to delete document.");
    }
  };

  const handleDownload = async (doc: PolicyDoc) => {
    try {
      const res = await api.get(`/api/policies/${doc.id}/download`, {
        responseType: 'blob'
      });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', doc.file_name);
      document.body.appendChild(link);
      link.click();
      link.parentNode?.removeChild(link);
    } catch (err) {
      console.error(err);
      toast.error("Failed to download file.");
    }
  };

  const handleView = async (doc: PolicyDoc) => {
    setViewingDoc(doc);
  };

  return (
    <div className="page-container">
      <PageHeader
        title="University Financial Policies"
        subtitle="Manage yearly college tuition price policies and view official scholarship & procedural documents."
      />

      <div className="tabs">
        <button
          type="button"
          className={`tab-btn ${activeTab === 'pricing' ? 'active' : ''}`}
          onClick={() => setActiveTab('pricing')}
        >
          <DollarSign size={15} /> Tuition Price Policy
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === 'documents' ? 'active' : ''}`}
          onClick={() => setActiveTab('documents')}
        >
          <FileText size={15} /> Policy Documents
        </button>
      </div>

      {activeTab === 'pricing' ? (
        <TuitionPricePolicyTab
          activeAcademicYear={lookups.active_academic_year}
          activeTerm={lookups.active_term}
          activeTxYear={lookups.active_tx_year}
          isAdmin={isAdmin}
          canEdit={canEdit}
        />
      ) : (
      <div className="pol-layout">
        <div className="pol-sidebar">
          <div className="card stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><FileText size={16} /> Browse Documents</h3>
            </div>

            <div className="form-group">
              <label>Academic Year</label>
              <select value={selectedYear} onChange={e => { setLoading(true); setSelectedYear(e.target.value); }}>
                {years.map(y => <option key={y} value={y}>{y}</option>)}
              </select>
            </div>

            {loading ? (
              <div style={{ display: 'flex', justifyContent: 'center', padding: '20px' }}>
                <span className="spinner-small" />
              </div>
            ) : docs.length === 0 ? (
              <div className="empty-state" style={{ padding: '28px 16px' }}>
                <div className="empty-state-icon"><FileText size={18} /></div>
                <p>No documents found for this year.</p>
              </div>
            ) : (
              <div className="pol-doc-list">
                {docs.map(doc => (
                  <div key={doc.id} className={`pol-doc-item ${viewingDoc?.id === doc.id ? 'active' : ''}`}>
                    <div className="pol-doc-info" onClick={() => handleView(doc)}>
                      <h4>{doc.title}</h4>
                      <span>Uploaded {new Date(doc.uploaded_at).toLocaleDateString()}</span>
                    </div>
                    <div className="row-gap" style={{ gap: '2px' }}>
                      <button type="button" className="btn-icon" onClick={() => handleDownload(doc)} title="Download">
                        <Download size={15} />
                      </button>
                      {isAdmin && (
                        <button type="button" className="btn-icon btn-icon-danger" onClick={() => handleDelete(doc)} title="Delete">
                          <Trash2 size={15} />
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {isAdmin && (
            <div className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title"><Upload size={16} /> Upload New Document</h3>
              </div>
              <form onSubmit={handleUpload} className="stack-md">
                <div className="form-group">
                  <label>Document Title</label>
                  <input
                    type="text"
                    required
                    placeholder="e.g. 2025 Scholarship Policy"
                    value={uploadTitle}
                    onChange={e => setUploadTitle(e.target.value)}
                  />
                </div>
                <div className="form-group">
                  <label>Academic Year</label>
                  <input
                    type="text"
                    required
                    placeholder="e.g. 2024/2025"
                    value={uploadYear}
                    onChange={e => setUploadYear(e.target.value)}
                  />
                </div>
                <div className="form-group">
                  <label>Select PDF File</label>
                  <label className={`dropzone ${uploadFile ? 'has-file' : ''}`} style={{ padding: '18px 12px' }}>
                    <input
                      type="file"
                      accept=".pdf"
                      required
                      className="dropzone-input"
                      onChange={e => setUploadFile(e.target.files?.[0] || null)}
                    />
                    <Upload size={18} />
                    <span className="dropzone-title">{uploadFile ? uploadFile.name : 'Choose PDF file'}</span>
                  </label>
                </div>
                <button type="submit" className="btn-primary btn-block" disabled={uploading}>
                  {uploading ? <span className="spinner-small" /> : <Upload size={16} />}
                  Upload Document
                </button>
              </form>
            </div>
          )}
        </div>

        <div className="card card-flush pol-viewer-card">
          {viewingDoc ? (
            <>
              <div className="card-header" style={{ padding: '14px 20px', marginBottom: 0 }}>
                <h3 className="card-title">{viewingDoc.title}</h3>
                <button type="button" className="btn-secondary btn-sm" onClick={() => setViewingDoc(null)}>Close Viewer</button>
              </div>
              <PdfIframe doc={viewingDoc} />
            </>
          ) : (
            <div className="empty-state" style={{ flex: 1, border: 'none', background: 'transparent' }}>
              <div className="empty-state-icon"><Eye size={20} /></div>
              <h3>Select a document to view</h3>
              <p>Click on any document from the list to preview it here.</p>
            </div>
          )}
        </div>
      </div>
      )}
    </div>
  );
}

function TuitionPricePolicyTab({
  activeAcademicYear,
  activeTerm,
  activeTxYear,
  isAdmin,
  canEdit,
}: {
  activeAcademicYear: string;
  activeTerm: string;
  activeTxYear: number;
  isAdmin: boolean;
  canEdit: boolean;
}) {
  const { toast, confirm } = useToast();
  const [pricingYears, setPricingYears] = useState<string[]>([]);
  const [selectedAy, setSelectedAy] = useState<string>(activeAcademicYear || '2025/2026');
  const [newYearInput, setNewYearInput] = useState('');
  const [colleges, setColleges] = useState<string[]>([]);
  const [drafts, setDrafts] = useState<Record<string, DraftCollegeRate>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [copySourceYear, setCopySourceYear] = useState('');
  const [copyPct, setCopyPct] = useState('0');
  const [copyOverwrite, setCopyOverwrite] = useState(false);
  const [copying, setCopying] = useState(false);

  const [recalculating, setRecalculating] = useState(false);
  const [recalcResult, setRecalcResult] = useState<RecalcResult | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  const applyPricingData = useCallback((data: PricingResponse) => {
    setColleges(data.colleges);
    const nextDrafts: Record<string, DraftCollegeRate> = {};
    for (const col of data.colleges) {
      nextDrafts[col] = { ug: '', pg: '', notes: '', updatedAt: null, updatedBy: null };
    }
    for (const p of data.policies) {
      if (!nextDrafts[p.college]) {
        nextDrafts[p.college] = { ug: '', pg: '', notes: '', updatedAt: null, updatedBy: null };
      }
      const entry = nextDrafts[p.college];
      if (p.level === 'UG') entry.ug = String(p.price_per_hr);
      if (p.level === 'PG') entry.pg = String(p.price_per_hr);
      if (p.notes) entry.notes = p.notes;
      if (p.updated_at && (!entry.updatedAt || p.updated_at > entry.updatedAt)) {
        entry.updatedAt = p.updated_at;
        entry.updatedBy = p.updated_by;
      }
    }
    setDrafts(nextDrafts);
  }, []);

  useEffect(() => {
    let active = true;
    const fetchYears = async () => {
      try {
        const res = await api.get<string[]>('/api/policies/pricing/years');
        if (active) setPricingYears(res.data);
      } catch (err) {
        console.error(err);
      }
    };
    void fetchYears();
    return () => { active = false; };
  }, [reloadTick]);

  useEffect(() => {
    if (!selectedAy) return;
    let active = true;
    const fetchPricing = async () => {
      try {
        const res = await api.get<PricingResponse>('/api/policies/pricing', {
          params: { academic_year: selectedAy },
        });
        if (active) applyPricingData(res.data);
      } catch (err: unknown) {
        if (active) toast.error(getApiErrorMessage(err, 'Failed to load tuition price policy.'));
      } finally {
        if (active) setLoading(false);
      }
    };
    void fetchPricing();
    return () => { active = false; };
  }, [selectedAy, reloadTick, applyPricingData, toast]);

  const handleAddYear = () => {
    const cleaned = newYearInput.trim().replace('-', '/');
    const match = cleaned.match(/^(\d{4})\/(\d{4})$/);
    if (!match || Number(match[2]) !== Number(match[1]) + 1) {
      toast.warning('Enter Academic Year as YYYY/YYYY+1 (e.g. 2026/2027).');
      return;
    }
    if (!pricingYears.includes(cleaned)) {
      setPricingYears((prev) => [cleaned, ...prev].sort().reverse());
    }
    setLoading(true);
    setSelectedAy(cleaned);
    setNewYearInput('');
  };

  const updateDraft = (college: string, field: 'ug' | 'pg' | 'notes', value: string) => {
    setDrafts((prev) => ({
      ...prev,
      [college]: {
        ...(prev[college] || { ug: '', pg: '', notes: '', updatedAt: null, updatedBy: null }),
        [field]: value,
      },
    }));
  };

  const handleSavePolicy = async () => {
    const items: Array<{ college: string; level: string; price_per_hr: number; notes: string | null }> = [];
    for (const col of colleges) {
      const d = drafts[col];
      if (!d) continue;
      if (d.ug.trim() !== '') {
        const val = Number(d.ug);
        if (isNaN(val) || val < 0) {
          toast.warning(`Invalid UG rate for ${col}.`);
          return;
        }
        items.push({ college: col, level: 'UG', price_per_hr: val, notes: d.notes.trim() || null });
      }
      if (d.pg.trim() !== '') {
        const val = Number(d.pg);
        if (isNaN(val) || val < 0) {
          toast.warning(`Invalid PG rate for ${col}.`);
          return;
        }
        items.push({ college: col, level: 'PG', price_per_hr: val, notes: d.notes.trim() || null });
      }
    }

    if (items.length === 0) {
      toast.warning('Enter at least one UG or PG rate before saving.');
      return;
    }

    setSaving(true);
    try {
      const res = await api.put<{ message: string }>('/api/policies/pricing', {
        academic_year: selectedAy,
        items,
      });
      toast.success(res.data.message);
      setLoading(true);
      setReloadTick((t) => t + 1);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to save price policy.'));
    } finally {
      setSaving(false);
    }
  };

  const handleCopyFromYear = async () => {
    if (!copySourceYear) {
      toast.warning('Select a source year to copy from.');
      return;
    }
    setCopying(true);
    try {
      const res = await api.post<{ message: string }>('/api/policies/pricing/copy', {
        source_year: copySourceYear,
        target_year: selectedAy,
        percent_change: Number(copyPct) || 0,
        overwrite: copyOverwrite,
      });
      toast.success(res.data.message);
      setLoading(true);
      setReloadTick((t) => t + 1);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to copy policy rates.'));
    } finally {
      setCopying(false);
    }
  };

  const handleRecalculateTerm = async () => {
    const ok = await confirm({
      title: `Recalculate ${activeTerm} ${activeTxYear}?`,
      message: `This will compare every billed student in ${activeTerm} ${activeTxYear} (${activeAcademicYear}) against the saved College + Level price policy, post tuition adjustments where rates changed, and automatically recalculate active scholarships.`,
      confirmLabel: 'Recalculate Term',
      variant: 'primary',
    });
    if (!ok) return;

    setRecalculating(true);
    setRecalcResult(null);
    try {
      const res = await api.post<RecalcResult>('/api/policies/pricing/recalculate-term', {
        academic_year: activeAcademicYear,
        term: activeTerm,
      });
      setRecalcResult(res.data);
      toast.success(res.data.message);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to recalculate active term.'));
    } finally {
      setRecalculating(false);
    }
  };

  const yearChoices = Array.from(new Set([...pricingYears, selectedAy, activeAcademicYear].filter(Boolean))).sort().reverse();
  const copyChoices = yearChoices.filter((y) => y !== selectedAy);

  return (
    <div className="stack-lg animate-fade-in">
      <div className="card stack-md">
        <div className="pol-pricing-toolbar">
          <div className="pol-pricing-controls">
            <div className="form-group">
              <label>Academic Year</label>
              <div className="row-gap">
                <select value={selectedAy} onChange={(e) => { setLoading(true); setSelectedAy(e.target.value); }} style={{ minWidth: '150px' }}>
                  {yearChoices.map((y) => (
                    <option key={y} value={y}>{y}</option>
                  ))}
                </select>
                {selectedAy === activeAcademicYear && (
                  <span className="badge badge-success">Active Year</span>
                )}
              </div>
            </div>

            {isAdmin && (
              <div className="form-group">
                <label>Add Academic Year</label>
                <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                  <input
                    type="text"
                    placeholder="e.g. 2026/2027"
                    value={newYearInput}
                    onChange={(e) => setNewYearInput(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && handleAddYear()}
                    style={{ width: '140px' }}
                  />
                  <button type="button" className="btn-secondary" onClick={handleAddYear}>
                    <Plus size={14} /> Add Year
                  </button>
                </div>
              </div>
            )}
          </div>

          {isAdmin && (
            <button type="button" className="btn-primary" onClick={handleSavePolicy} disabled={saving || loading}>
              {saving ? <span className="spinner-small" /> : <Save size={15} />} Save Price Policy
            </button>
          )}
        </div>

        {isAdmin && copyChoices.length > 0 && (
          <div className="pol-copy-panel">
            <div className="form-group">
              <label>Copy From Year</label>
              <select value={copySourceYear} onChange={(e) => setCopySourceYear(e.target.value)}>
                <option value="">-- Select Source Year --</option>
                {copyChoices.map((y) => <option key={y} value={y}>{y}</option>)}
              </select>
            </div>
            <div className="form-group" style={{ width: '130px' }}>
              <label>% Adjustment</label>
              <input
                type="number"
                step="0.5"
                value={copyPct}
                onChange={(e) => setCopyPct(e.target.value)}
              />
            </div>
            <label className="checkbox-label" style={{ paddingBottom: '6px' }}>
              <input
                type="checkbox"
                checked={copyOverwrite}
                onChange={(e) => setCopyOverwrite(e.target.checked)}
              />
              Overwrite existing
            </label>
            <button type="button" className="btn-secondary" onClick={handleCopyFromYear} disabled={copying || !copySourceYear}>
              {copying ? <span className="spinner-small" /> : <Copy size={14} />} Copy to {selectedAy}
            </button>
          </div>
        )}

        {loading ? (
          <div style={{ display: 'flex', justifyContent: 'center', padding: '28px' }}>
            <span className="spinner-large" />
          </div>
        ) : (
          <div className="table-wrapper">
            <table className="data-table">
              <thead>
                <tr>
                  <th>College</th>
                  <th>UG Rate / CH (EGP)</th>
                  <th>PG Rate / CH (EGP)</th>
                  <th>Notes</th>
                  <th>Last Updated</th>
                </tr>
              </thead>
              <tbody>
                {colleges.map((col) => {
                  const row = drafts[col] || { ug: '', pg: '', notes: '', updatedAt: null, updatedBy: null };
                  return (
                    <tr key={col}>
                      <td><strong>{col}</strong></td>
                      <td>
                        {isAdmin ? (
                          <input
                            type="number"
                            min="0"
                            step="50"
                            className="pol-rate-input"
                            placeholder="Not set"
                            value={row.ug}
                            onChange={(e) => updateDraft(col, 'ug', e.target.value)}
                          />
                        ) : (
                          <span className="numeric">{row.ug ? `${Number(row.ug).toLocaleString()} EGP` : '—'}</span>
                        )}
                      </td>
                      <td>
                        {isAdmin ? (
                          <input
                            type="number"
                            min="0"
                            step="50"
                            className="pol-rate-input"
                            placeholder="Not set"
                            value={row.pg}
                            onChange={(e) => updateDraft(col, 'pg', e.target.value)}
                          />
                        ) : (
                          <span className="numeric">{row.pg ? `${Number(row.pg).toLocaleString()} EGP` : '—'}</span>
                        )}
                      </td>
                      <td>
                        {isAdmin ? (
                          <input
                            type="text"
                            placeholder="Optional note..."
                            value={row.notes}
                            onChange={(e) => updateDraft(col, 'notes', e.target.value)}
                          />
                        ) : (
                          <span>{row.notes || '—'}</span>
                        )}
                      </td>
                      <td className="text-muted" style={{ fontSize: '0.78rem', whiteSpace: 'nowrap' }}>
                        {row.updatedAt
                          ? `${new Date(row.updatedAt).toLocaleDateString()}${row.updatedBy ? ` (${row.updatedBy})` : ''}`
                          : '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {canEdit && selectedAy === activeAcademicYear && (
        <div className="card stack-md">
          <div className="row-between" style={{ flexWrap: 'wrap', gap: '12px' }}>
            <div>
              <h3 className="card-title"><RefreshCw size={17} /> Recalculate Active Term Tuition &amp; Scholarships</h3>
              <p className="text-muted" style={{ margin: '4px 0 0', fontSize: '0.86rem' }}>
                If you updated rates after billing hours were already uploaded for <strong>{activeTerm} {activeTxYear} ({activeAcademicYear})</strong>,
                run recalculation to post tuition deltas and automatically update active scholarships.
              </p>
            </div>
            <button type="button" className="btn-primary" onClick={handleRecalculateTerm} disabled={recalculating}>
              {recalculating ? <span className="spinner-small" /> : <RefreshCw size={15} />} Recalculate {activeTerm} {activeTxYear}
            </button>
          </div>

          {recalcResult && (
            <div className="alert alert-success animate-fade-in" style={{ marginBottom: 0 }}>
              <div className="alert-body">
                <CheckCircle size={18} />
                <span>
                  {recalcResult.message} (Scanned: {recalcResult.students_scanned}, Tuition adjustments: {recalcResult.recalculated_count},
                  Scholarship adjustments: {recalcResult.scholarship_adjustments_count}
                  {recalcResult.skipped_missing_rate > 0 ? `, Skipped missing rate: ${recalcResult.skipped_missing_rate}` : ''}
                  {recalcResult.batch_id ? `, Batch: ${recalcResult.batch_id}` : ''})
                </span>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Subcomponent to handle fetching blob and rendering iframe securely
function PdfIframe({ doc }: { doc: PolicyDoc }) {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let url = '';
    const fetchBlob = async () => {
      setLoading(true);
      try {
        const res = await api.get(`/api/policies/${doc.id}/download`, {
          responseType: 'blob'
        });
        url = window.URL.createObjectURL(new Blob([res.data], { type: 'application/pdf' }));
        setBlobUrl(url);
      } catch (err) {
        console.error(err);
      } finally {
        setLoading(false);
      }
    };
    fetchBlob();
    return () => {
      if (url) window.URL.revokeObjectURL(url);
    };
  }, [doc.id]);

  if (loading) return <div className="spinner-large" style={{ margin: 'auto' }}></div>;
  if (!blobUrl) return <div className="alert alert-danger" style={{ margin: '20px' }}>Failed to load PDF preview.</div>;

  return (
    <iframe src={blobUrl} className="pol-iframe" title={doc.title} />
  );
}
