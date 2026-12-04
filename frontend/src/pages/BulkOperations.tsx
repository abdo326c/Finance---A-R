import React, { useState } from 'react';
import { UploadCloud, Download, AlertTriangle, CheckCircle, FileSpreadsheet, Server } from 'lucide-react';
import './BulkOperations.css';
import PowerCampusSync from '../components/PowerCampusSync';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';

interface BulkResult {
  batch_id: string;
  success_count: number;
  failed_count: number;
  failed_rows: Array<Record<string, unknown>>;
}

const BULK_TYPES = [
  "Bulk Payments",
  "Bulk Invoices (Tuition)",
  "Bulk Other Fees",
  "Credit Hours Adjustments",
  "Update Student Rates",
  "General Adjustments",
  "Bulk Scholarships",
  "Bulk Academic Status",
  "Bulk Financial Status",
  "Bulk Siblings",
  "Bulk Sponsors",
];

export default function BulkOperations() {
  const { toast } = useToast();
  const [bType, setBType] = useState(BULK_TYPES[0]);
  const [file, setFile] = useState<File | null>(null);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<BulkResult | null>(null);
  const [errorMsg, setErrorMsg] = useState('');
  const [activeTab, setActiveTab] = useState<'standard' | 'power-campus'>('standard');

  const handleDownloadTemplate = async () => {
    try {
      const response = await api.get(`/api/bulk/template/${encodeURIComponent(bType)}`, {
        responseType: 'blob'
      });
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Tpl_${bType.replace(/ /g, '_')}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (err) {
      console.error(err);
      toast.error('Failed to download template.');
    }
  };

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file) return;

    setLoading(true);
    setErrorMsg('');
    setResult(null);

    const formData = new FormData();
    formData.append('b_type', bType);
    formData.append('file', file);

    try {
      const response = await api.post('/api/bulk/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      setResult(response.data);
      if (response.data.failed_count > 0) {
        toast.warning(`Batch completed: ${response.data.success_count} succeeded, ${response.data.failed_count} failed.`);
      } else {
        toast.success(`Batch ${response.data.batch_id} succeeded (${response.data.success_count} rows).`);
      }
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err, 'An error occurred during upload.');
      setErrorMsg(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="page-container bulk-page">
      <div className="page-header">
        <h1><FileSpreadsheet size={28} style={{ marginRight: '10px' }} /> Bulk Financial Operations</h1>
        <p>Process hundreds of transactions simultaneously using Excel templates or Power Campus sync.</p>
      </div>

      <div className="tab-navigation" style={{ display: 'flex', gap: '10px', marginBottom: '20px' }}>
        <button 
          className={`tab-btn ${activeTab === 'power-campus' ? 'active' : ''}`} 
          onClick={() => setActiveTab('power-campus')}
          style={{ flex: 1, padding: '12px', fontSize: '1.05rem', fontWeight: 600, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px', border: 'none', background: activeTab === 'power-campus' ? 'var(--primary-color)' : 'var(--surface-color)', color: activeTab === 'power-campus' ? '#fff' : 'var(--text-primary)', borderRadius: '8px', cursor: 'pointer', transition: 'all 0.2s' }}
        >
          <Server size={20} /> Power Campus Sync
        </button>
        <button 
          className={`tab-btn ${activeTab === 'standard' ? 'active' : ''}`} 
          onClick={() => setActiveTab('standard')}
          style={{ flex: 1, padding: '12px', fontSize: '1.05rem', fontWeight: 600, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px', border: 'none', background: activeTab === 'standard' ? 'var(--primary-color)' : 'var(--surface-color)', color: activeTab === 'standard' ? '#fff' : 'var(--text-primary)', borderRadius: '8px', cursor: 'pointer', transition: 'all 0.2s' }}
        >
          <FileSpreadsheet size={20} /> Standard Bulk Imports
        </button>
      </div>

      {activeTab === 'power-campus' ? (
        <PowerCampusSync />
      ) : (
        <>
          <div className="bulk-container glass-panel">
        <div className="bulk-form-section">
          <h3>1. Select Operation Type</h3>
          <div className="type-selector">
            {BULK_TYPES.map(type => (
              <label key={type} className={`type-radio ${bType === type ? 'active' : ''}`}>
                <input 
                  type="radio" 
                  name="bulkType" 
                  value={type} 
                  checked={bType === type}
                  onChange={(e) => setBType(e.target.value)} 
                />
                {type}
              </label>
            ))}
          </div>

          <div className="template-download">
            <p><strong>Note:</strong> Delete the example row (ID: 0) before uploading.</p>
            <button onClick={handleDownloadTemplate} className="btn-secondary">
              <Download size={16} /> Download Template
            </button>
          </div>

          <h3>2. Upload Excel File</h3>
          <form onSubmit={handleUpload} className="upload-form">
            <div className="file-input-wrapper">
              <input 
                type="file" 
                accept=".xlsx" 
                onChange={(e) => setFile(e.target.files ? e.target.files[0] : null)} 
                className="file-input"
                id="bulk-file"
              />
              <label htmlFor="bulk-file" className="file-label">
                <UploadCloud size={24} />
                <span>{file ? file.name : "Click to select or drag and drop .xlsx file"}</span>
              </label>
            </div>

            <button type="submit" className="btn-primary bulk-submit" disabled={!file || loading}>
              {loading ? <div className="spinner-small"></div> : <CheckCircle size={18} />} 
              Confirm & Run Batch
            </button>
          </form>

          {errorMsg && (
            <div className="error-banner">
              <AlertTriangle size={20} />
              <span>{errorMsg}</span>
            </div>
          )}
        </div>
      </div>

      {result && (
        <div className="bulk-results glass-panel animate-fade-in">
          <h3>Batch Results (ID: {result.batch_id})</h3>
          
          <div className="result-stats">
            <div className="stat-card success">
              <div className="stat-label">Successfully Processed</div>
              <div className="stat-value">{result.success_count}</div>
            </div>
            <div className={`stat-card ${result.failed_count > 0 ? 'error' : 'neutral'}`}>
              <div className="stat-label">Failed / Skipped</div>
              <div className="stat-value">{result.failed_count}</div>
            </div>
          </div>

          {result.failed_count > 0 && (
            <div className="failed-rows">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px', gap: '10px', flexWrap: 'wrap' }}>
                <h4 style={{ margin: 0, display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--danger)' }}>
                  <AlertTriangle size={18} /> Failed Rows
                </h4>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => downloadRowsAsExcel(result.failed_rows, `Failed_${bType.replace(/ /g, '_')}_${result.batch_id}.xlsx`)}
                >
                  <Download size={16} /> Download Failed Rows (.xlsx)
                </button>
              </div>
              <div className="table-responsive">
                <table className="modern-table">
                  <thead>
                    <tr>
                      <th>ID</th>
                      <th>Error Reason</th>
                      {/* Dynamically show keys from the first failed row excluding ID/Error */}
                      {Object.keys(result.failed_rows[0] || {})
                        .filter(k => k !== 'ID' && k !== 'Error Reason')
                        .slice(0, 5)
                        .map(k => <th key={k}>{k}</th>)}
                    </tr>
                  </thead>
                  <tbody>
                    {result.failed_rows.map((row, idx) => (
                      <tr key={idx}>
                        <td>{String(row.ID ?? row['Student ID'] ?? '')}</td>
                        <td style={{color: '#e74c3c', fontWeight: 'bold'}}>{String(row['Error Reason'] ?? '')}</td>
                        {Object.keys(result.failed_rows[0] || {})
                        .filter(k => k !== 'ID' && k !== 'Error Reason')
                        .slice(0, 5)
                        .map(k => <td key={k}>{String(row[k] ?? '')}</td>)}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}
        </>
      )}
    </div>
  );
}
