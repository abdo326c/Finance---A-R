import React, { useState, useEffect } from 'react';
import { FileText, Download, Trash2, Eye, Upload, DollarSign } from 'lucide-react';
import './Policies.css';
import { api, BULK_TIMEOUT_MS } from '../utils/api';
import { useToast } from '../context/useToast';
import { useLookups } from '../context/useLookups';
import { isAdmin as checkIsAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';
import TuitionPricePolicyTab from './policies/TuitionPricePolicyTab';

interface PolicyDoc {
  id: number;
  title: string;
  academic_year: string;
  file_name: string;
  uploaded_by: string;
  uploaded_at: string;
}


export default function Policies() {
  const { toast, confirm } = useToast();
  const { lookups, refreshLookups } = useLookups();
  const [activeTab, setActiveTab] = useState<'pricing' | 'documents'>('pricing');
  const [docs, setDocs] = useState<PolicyDoc[]>([]);
  const [years, setYears] = useState<string[]>([]);
  const [selectedYear, setSelectedYear] = useState<string>('');
  const [loading, setLoading] = useState(true);
  const [reloadCount, setReloadCount] = useState(0);
  const [isAdmin] = useState(() => checkIsAdmin());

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
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: BULK_TIMEOUT_MS,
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
          usdToEgp={lookups.usd_to_egp}
          onUsdRateSaved={refreshLookups}
          isAdmin={isAdmin}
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
