import React, { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { UploadCloud, Download, AlertTriangle, CheckCircle, FileSpreadsheet, Server, Calendar, Info, RefreshCw } from 'lucide-react';
import './BulkOperations.css';
import PowerCampusSync from '../components/PowerCampusSync';
import FawryLiveSync from '../components/FawryLiveSync';
import { api, BULK_TIMEOUT_MS } from '../utils/api';
import { useToast } from '../context/useToast';
import { useLookups } from '../context/useLookups';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage, getApiRejectedRows } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

interface BulkResult {
  batch_id: string;
  success_count: number;
  failed_count: number;
  failed_rows: Array<Record<string, unknown>>;
  invoiced_count?: number;
  recalculated_count?: number;
  unchanged_count?: number;
  scholarship_adjustments_count?: number;
}

const BULK_TYPES = [
  "Bulk Payments",
  "Bulk Invoices (Tuition)",
  "Bulk Other Fees",
  "Credit Hours Adjustments",
  "Update Student Rates",
  "Update Student Master Data",
  "General Adjustments",
  "Bulk Scholarships",
  "Bulk Academic Status",
  "Bulk Financial Status",
  "Bulk Siblings",
  "Bulk Sponsors",
];

export default function BulkOperations() {
  const { toast } = useToast();
  const { lookups } = useLookups();
  const [bType, setBType] = useState(BULK_TYPES[0]);
  const [file, setFile] = useState<File | null>(null);
  const [useActivePeriod, setUseActivePeriod] = useState(true);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<BulkResult | null>(null);
  const [rejectedRows, setRejectedRows] = useState<Array<Record<string, unknown>>>([]);
  const [errorMsg, setErrorMsg] = useState('');
  const [searchParams, setSearchParams] = useSearchParams();
  const rawTab = searchParams.get('tab');
  const activeTab: 'standard' | 'power-campus' | 'fawry-sync' =
    rawTab === 'fawry-sync' || rawTab === 'power-campus' ? rawTab : 'standard';
  const setActiveTab = (next: 'standard' | 'power-campus' | 'fawry-sync') => {
    setSearchParams({ tab: next }, { replace: true });
  };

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
    setRejectedRows([]);

    const formData = new FormData();
    formData.append('b_type', bType);
    formData.append('use_active_period', useActivePeriod ? 'true' : 'false');
    formData.append('file', file);

    try {
      const response = await api.post('/api/bulk/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: BULK_TIMEOUT_MS,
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
      setRejectedRows(getApiRejectedRows(err));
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
        <FawryLiveSync key={searchParams.get('source') || 'fawry'} initialSource={searchParams.get('source') === 'bm' ? 'bm' : 'fawry'} />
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
              <div className="row-gap" style={{ flexWrap: 'wrap' }}>
                <span className="badge badge-info">
                  <Calendar size={12} /> Active Period: {lookups.active_academic_year} &middot; {lookups.active_term} ({lookups.active_tx_year})
                </span>
                <p style={{ margin: 0 }}><strong>Note:</strong> Delete the example row (ID: 0) before uploading.</p>
              </div>
              <button type="button" onClick={handleDownloadTemplate} className="btn-secondary">
                <Download size={15} /> Download Template
              </button>
            </div>

            {bType === 'Update Student Master Data' && (
              <div className="alert alert-info" style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  <Info size={16} />
                  <span>
                    <strong>Partial Master Data Update:</strong> Include <code>ID</code> (or <code>Student ID</code>) plus
                    only the columns you want to update (e.g. <code>Level</code>, <code>Nationality</code>,{' '}
                    <code>Mobile</code>, <code>Email</code>, <code>College</code>, <code>Program</code>). Blank cells and
                    omitted columns remain untouched.
                  </span>
                </div>
              </div>
            )}

            {bType === 'Bulk Payments' && (
              <div className="alert alert-info" style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  <Info size={16} />
                  <span>
                    <strong>Auto-Invoice for Other Fees:</strong> Include optional <code>Mapping</code> and{' '}
                    <code>Item Name</code> columns in your Excel file. Whenever a row has <code>Mapping = Other Fees</code>, the
                    system automatically posts a matching Other Fees invoice (same item name &amp; amount) alongside the payment.
                  </span>
                </div>
              </div>
            )}

            {bType === 'Bulk Invoices (Tuition)' && (
              <div className="alert alert-info" style={{ marginBottom: 0 }}>
                <div className="alert-body" style={{ flexDirection: 'column', alignItems: 'flex-start', gap: '8px' }}>
                  <div className="row-gap">
                    <Info size={16} />
                    <span>
                      <strong>Policy-Driven Billing &amp; Recalculation:</strong> Regular <code>Hours</code> and optional{' '}
                      <code>Remedial_Hours</code> are multiplied by the{' '}
                      <strong>{lookups.active_academic_year}</strong> College + Level Price Policy (using <strong>EGP</strong>{' '}
                      for Egyptian students and <strong>USD</strong> for Non-Egyptian students). Re-uploading posts only the
                      tuition delta and automatically recalculates active scholarships.
                    </span>
                  </div>
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={useActivePeriod}
                      onChange={(e) => setUseActivePeriod(e.target.checked)}
                    />
                    Apply Active Academic Year &amp; Term ({lookups.active_academic_year} &middot; {lookups.active_term}) to all uploaded rows
                  </label>
                </div>
              </div>
            )}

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

            {rejectedRows.length > 0 && (
              <div className="stack-md">
                <div className="row-between">
                  <h4 className="card-title text-danger" style={{ margin: 0 }}>
                    <AlertTriangle size={17} /> Upload Rejected — Module Mismatch Report ({rejectedRows.length})
                  </h4>
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => downloadRowsAsExcel(rejectedRows, `Rejected_${bType.replace(/ /g, '_')}.xlsx`)}
                  >
                    <Download size={14} /> Download Rejection Report (.xlsx)
                  </button>
                </div>
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>ID</th>
                        <th>Name</th>
                        <th>Error Reason</th>
                        {rejectedRows.some(r => r['Other Module']) && <th>Other Module</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {rejectedRows.map((row, idx) => (
                        <tr key={idx}>
                          <td>{String(row.ID ?? row['Student ID'] ?? row.student_id ?? '')}</td>
                          <td>{String(row.Name ?? row.name ?? '')}</td>
                          <td className="text-danger" style={{ fontWeight: 600 }}>{String(row['Error Reason'] ?? row.reason ?? '')}</td>
                          {rejectedRows.some(r => r['Other Module']) && (
                            <td>{String(row['Other Module'] ?? '—')}</td>
                          )}
                        </tr>
                      ))}
                    </tbody>
                  </table>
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

              {result.invoiced_count !== undefined && (
                <div className="kpi-grid kpi-grid-4" style={{ marginBottom: 0 }}>
                  <div className="kpi-card">
                    <span className="kpi-label">New Invoices</span>
                    <div className="kpi-value">{result.invoiced_count}</div>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Tuition Recalculated</span>
                    <div className="kpi-value text-primary">{result.recalculated_count ?? 0}</div>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Unchanged</span>
                    <div className="kpi-value text-muted">{result.unchanged_count ?? 0}</div>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Scholarship Recalcs</span>
                    <div className="kpi-value text-success">{result.scholarship_adjustments_count ?? 0}</div>
                  </div>
                </div>
              )}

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
