import React, { useState } from 'react';
import { UploadCloud, Download, AlertTriangle, CheckCircle, FileSpreadsheet, Server, RefreshCw } from 'lucide-react';
import './BulkOperations.css';
import PowerCampusSync from '../components/PowerCampusSync';
import FawryLiveSync from '../components/FawryLiveSync';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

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
  const [activeTab, setActiveTab] = useState<'standard' | 'power-campus' | 'fawry-sync'>('standard');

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
    <div className="page-container">
      <PageHeader
        title="Bulk Financial Operations"
        subtitle="Process batches simultaneously using Excel templates or Power Campus sync."
      />

      <div className="tabs">
        <button
          type="button"
          className={`tab-btn ${activeTab === 'fawry-sync' ? 'active' : ''}`}
          onClick={() => setActiveTab('fawry-sync')}
        >
          <RefreshCw size={15} /> Fawry Live Sync
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === 'power-campus' ? 'active' : ''}`}
          onClick={() => setActiveTab('power-campus')}
        >
          <Server size={15} /> Power Campus Sync
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === 'standard' ? 'active' : ''}`}
          onClick={() => setActiveTab('standard')}
        >
          <FileSpreadsheet size={15} /> Standard Bulk Imports
        </button>
      </div>

      {activeTab === 'fawry-sync' ? (
        <FawryLiveSync />
      ) : activeTab === 'power-campus' ? (
        <PowerCampusSync />
      ) : (
        <div className="stack-lg">
          <div className="card stack-lg">
            <div>
              <h3 className="bulk-section-heading">1. Select Operation Type</h3>
              <div className="bulk-pills">
                {BULK_TYPES.map(type => (
                  <label key={type} className={`bulk-pill ${bType === type ? 'active' : ''}`}>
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
            </div>

            <div className="bulk-template-bar">
              <p><strong>Note:</strong> Delete the example row (ID: 0) before uploading.</p>
              <button type="button" onClick={handleDownloadTemplate} className="btn-secondary">
                <Download size={15} /> Download Template
              </button>
            </div>

            <div>
              <h3 className="bulk-section-heading">2. Upload Excel File</h3>
              <form onSubmit={handleUpload} className="stack-md">
                <label htmlFor="bulk-file" className={`dropzone ${file ? 'has-file' : ''}`}>
                  <input
                    type="file"
                    accept=".xlsx"
                    onChange={(e) => setFile(e.target.files ? e.target.files[0] : null)}
                    className="dropzone-input"
                    id="bulk-file"
                  />
                  <UploadCloud size={24} />
                  <span className="dropzone-title">{file ? file.name : 'Click to select or drag and drop .xlsx file'}</span>
                  <span className="dropzone-sub">Microsoft Excel (.xlsx)</span>
                </label>

                <div>
                  <button type="submit" className="btn-primary" disabled={!file || loading}>
                    {loading ? <span className="spinner-small" /> : <CheckCircle size={16} />}
                    Confirm &amp; Run Batch
                  </button>
                </div>
              </form>
            </div>

            {errorMsg && (
              <div className="alert alert-danger" style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  <AlertTriangle size={18} />
                  <span>{errorMsg}</span>
                </div>
              </div>
            )}
          </div>

          {result && (
            <div className="card stack-md animate-fade-in">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Batch Results (ID: {result.batch_id})</h3>
              </div>

              <div className="kpi-grid kpi-grid-2" style={{ marginBottom: 0 }}>
                <div className="kpi-card">
                  <span className="kpi-label">Successfully Processed</span>
                  <div className="kpi-value text-success">{result.success_count}</div>
                </div>
                <div className="kpi-card">
                  <span className="kpi-label">Failed / Skipped</span>
                  <div className={`kpi-value ${result.failed_count > 0 ? 'text-danger' : ''}`}>{result.failed_count}</div>
                </div>
              </div>

              {result.failed_count > 0 && (
                <div className="stack-md">
                  <div className="row-between">
                    <h4 className="card-title text-danger">
                      <AlertTriangle size={17} /> Failed Rows
                    </h4>
                    <button
                      type="button"
                      className="btn-secondary btn-sm"
                      onClick={() => downloadRowsAsExcel(result.failed_rows, `Failed_${bType.replace(/ /g, '_')}_${result.batch_id}.xlsx`)}
                    >
                      <Download size={14} /> Download Failed Rows (.xlsx)
                    </button>
                  </div>
                  <div className="table-wrapper">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>ID</th>
                          <th>Error Reason</th>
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
                            <td className="text-danger" style={{ fontWeight: 600 }}>{String(row['Error Reason'] ?? '')}</td>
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
        </div>
      )}
    </div>
  );
}
