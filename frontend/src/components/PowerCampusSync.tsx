import React, { useState } from 'react';
import Papa from 'papaparse';
import { UploadCloud, CheckCircle, AlertTriangle, Download } from 'lucide-react';
import * as XLSX from 'xlsx';
import { api, BULK_TIMEOUT_MS } from '../utils/api';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';

interface PCPreviewRow {
  csv_row_index: number;
  student_id: number;
  student_name: string;
  pc_charge_credit_number: string | null;
  pc_receipt_number: string | null;
  entry_date: string;
  term: string;
  academic_year: number;
  summary_type: string;
  charge_credit_type: string;
  amount: number;
  raw_desc: string;
  charge_code: string;
  computed_desc: string;
  hours_change: number;
  transaction_type: string;
  scholarship_type_id: number | null;
  scholarship_percentage: number | null;
}

interface PCPreviewResponse {
  valid_rows: PCPreviewRow[];
  skipped_rows: Array<Record<string, string | null>>;
  summary_counts: Record<string, { count: number; amount: number }>;
}

interface PCCommitResponse {
  message: string;
  batch_id: string;
  imported_count: number;
}

export default function PowerCampusSync() {
  const { toast, confirm } = useToast();
  const [file, setFile] = useState<File | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  
  const [csvData, setCsvData] = useState<Array<Record<string, string>>>([]);

  // Selected filters
  const [filters, setFilters] = useState({
    startDate: '',
    endDate: '',
    term: '',
    year: '',
    chargeType: '',
    summaryType: '',
    chargeCode: ''
  });

  // Preview data
  const [previewData, setPreviewData] = useState<PCPreviewResponse | null>(null);
  
  // Commit status
  const [commitStatus, setCommitStatus] = useState<PCCommitResponse | null>(null);

  const handleFileDrop = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selectedFile = e.target.files?.[0];
    if (!selectedFile) return;
    
    setFile(selectedFile);
    setPreviewData(null);
    setCommitStatus(null);
    setFilters({ startDate: '', endDate: '', term: '', year: '', chargeType: '', summaryType: '', chargeCode: '' });

    // Parse CSV to extract unique values
    Papa.parse<Record<string, string>>(selectedFile, {
      header: true,
      skipEmptyLines: true,
      complete: (results) => {
        setCsvData(results.data);
      }
    });
  };

  const handleFilterChange = (field: string, value: string) => {
    // When an upstream filter changes, we might want to clear downstream filters if their current value is no longer valid.
    // For simplicity, we just set the filter and let the dropdown show it as invalid/empty if it's gone, 
    // but the best UX is to reset downstream filters.
    setFilters(prev => {
      const next = { ...prev, [field]: value };
      if (field === 'year') { next.term = ''; next.chargeType = ''; next.summaryType = ''; next.chargeCode = ''; }
      if (field === 'term') { next.chargeType = ''; next.summaryType = ''; next.chargeCode = ''; }
      if (field === 'chargeType') { next.summaryType = ''; next.chargeCode = ''; }
      if (field === 'summaryType') { next.chargeCode = ''; }
      return next;
    });
  };

  // Compute smart cascading options
  const getCascadedOptions = () => {
    let filtered = csvData;
    
    // Year options are always all years
    const years = Array.from(new Set(filtered.map(r => String(r.ACADEMIC_YEAR || '').trim()).filter(Boolean))).sort();
    
    // Term options depend on Year
    if (filters.year) filtered = filtered.filter(r => String(r.ACADEMIC_YEAR || '').trim() === filters.year);
    const terms = Array.from(new Set(filtered.map(r => String(r.ACADEMIC_TERM || '').trim()).filter(Boolean))).sort();
    
    // ChargeType options depend on Year + Term
    if (filters.term) filtered = filtered.filter(r => String(r.ACADEMIC_TERM || '').trim() === filters.term);
    const chargeTypes = Array.from(new Set(filtered.map(r => String(r.CHARGE_CREDIT_TYPE || '').trim()).filter(Boolean))).sort();
    
    // SummaryType options depend on Year + Term + ChargeType
    if (filters.chargeType) filtered = filtered.filter(r => String(r.CHARGE_CREDIT_TYPE || '').trim() === filters.chargeType);
    const summaryTypes = Array.from(new Set(filtered.map(r => String(r.SUMMARY_TYPE || '').trim()).filter(Boolean))).sort();
    
    // ChargeCode options depend on Year + Term + ChargeType + SummaryType
    if (filters.summaryType) filtered = filtered.filter(r => String(r.SUMMARY_TYPE || '').trim() === filters.summaryType);
    const chargeCodes = Array.from(new Set(filtered.map(r => String(r.CHARGE_CREDIT_CODE || '').trim()).filter(Boolean))).sort();

    return { years, terms, chargeTypes, summaryTypes, chargeCodes };
  };

  const dynamicOptions = getCascadedOptions();

  const generatePreview = async () => {
    if (!file) return;
    setLoading(true);
    setErrorMsg('');
    setPreviewData(null);
    setCommitStatus(null);

    const formData = new FormData();
    formData.append('file', file);
    formData.append('filters', JSON.stringify(filters));

    try {
      const response = await api.post('/api/bulk/power-campus/preview', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: BULK_TIMEOUT_MS,
      });
      setPreviewData(response.data);
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err, 'Failed to generate preview.');
      setErrorMsg(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  };

  const exportAuditExcel = () => {
    if (!previewData) return;
    
    // Combine valid and skipped rows for the audit report
    const auditRows = [
      ...previewData.valid_rows.map((r) => ({
        Status: 'Ready',
        Error_Reason: '',
        ...r
      })),
      ...previewData.skipped_rows.map((r) => ({
        Status: 'Skipped',
        Error_Reason: r['Error Reason'] ?? '',
        ...r
      }))
    ];

    const ws = XLSX.utils.json_to_sheet(auditRows);
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Audit Preview");
    XLSX.writeFile(wb, `PC_Audit_Preview_${new Date().getTime()}.xlsx`, {
      compression: true,
      bookSST: true,
    });
  };

  const commitBatch = async () => {
    if (!previewData?.valid_rows?.length) return;
    const ok = await confirm({
      title: 'Post PowerCampus Batch?',
      message: `Are you sure you want to post ${previewData.valid_rows.length} transactions to the database?`,
      confirmLabel: 'Confirm & Post',
      variant: 'primary',
    });
    if (!ok) return;

    setLoading(true);
    setErrorMsg('');

    try {
      const response = await api.post('/api/bulk/power-campus/commit', {
        rows: previewData.valid_rows
      }, { timeout: BULK_TIMEOUT_MS });
      setCommitStatus(response.data);
      setPreviewData(null);
      setFile(null);
      toast.success(`Batch ${response.data.batch_id} posted (${response.data.imported_count} transactions).`);
    } catch (err: unknown) {
      const msg = getApiErrorMessage(err, 'Failed to commit batch.');
      setErrorMsg(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="stack-lg">
      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title">1. Select File &amp; Filters</h3>
        </div>

        <label htmlFor="pc-file" className={`dropzone ${file ? 'has-file' : ''}`}>
          <input
            type="file"
            accept=".csv"
            onChange={handleFileDrop}
            className="dropzone-input"
            id="pc-file"
          />
          <UploadCloud size={24} />
          <span className="dropzone-title">{file ? file.name : 'Click to select Power Campus .csv export'}</span>
          <span className="dropzone-sub">CSV ledger export</span>
        </label>

        {file && (
          <div className="form-grid cols-auto">
            <div className="form-group">
              <label>Year</label>
              <select value={filters.year} onChange={e => handleFilterChange('year', e.target.value)}>
                <option value="">All Years</option>
                {dynamicOptions.years.map(y => <option key={y} value={y}>{y}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label>Term</label>
              <select value={filters.term} onChange={e => handleFilterChange('term', e.target.value)}>
                <option value="">All Terms</option>
                {dynamicOptions.terms.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label>Charge/Credit Type</label>
              <select value={filters.chargeType} onChange={e => handleFilterChange('chargeType', e.target.value)}>
                <option value="">All Types</option>
                {dynamicOptions.chargeTypes.map(c => <option key={c} value={c}>{c === 'C' ? 'Charge (C)' : c === 'R' ? 'Receipt (R)' : c === 'D' ? 'Discount (D)' : c}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label>Summary Type</label>
              <select value={filters.summaryType} onChange={e => handleFilterChange('summaryType', e.target.value)}>
                <option value="">All Summary Types</option>
                {dynamicOptions.summaryTypes.map(s => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label>Charge Code</label>
              <select value={filters.chargeCode} onChange={e => handleFilterChange('chargeCode', e.target.value)}>
                <option value="">All Codes</option>
                {dynamicOptions.chargeCodes.map(c => <option key={c} value={c}>{c}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label>Start Date</label>
              <input type="date" value={filters.startDate} onChange={e => handleFilterChange('startDate', e.target.value)} />
            </div>

            <div className="form-group">
              <label>End Date</label>
              <input type="date" value={filters.endDate} onChange={e => handleFilterChange('endDate', e.target.value)} />
            </div>
          </div>
        )}

        <button
          type="button"
          onClick={generatePreview}
          disabled={!file || loading}
          className="btn-secondary btn-block"
        >
          {loading && !previewData && !commitStatus && <span className="spinner-small" />}
          {loading && !previewData && !commitStatus ? 'Parsing & Validating...' : 'Generate Audit Preview'}
        </button>

        {errorMsg && (
          <div className="alert alert-danger" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <AlertTriangle size={17} />
              <span>{errorMsg}</span>
            </div>
          </div>
        )}
      </div>

      {previewData && (
        <div className="card stack-md animate-fade-in">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">2. Preview &amp; Audit</h3>
            <button type="button" onClick={exportAuditExcel} className="btn-secondary btn-sm">
              <Download size={14} /> Export Audit Excel
            </button>
          </div>

          <div className="kpi-grid kpi-grid-3" style={{ marginBottom: 0 }}>
            <div className="kpi-card">
              <span className="kpi-label">Valid Rows</span>
              <div className="kpi-value text-success">{previewData.valid_rows.length}</div>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Skipped / Errors</span>
              <div className={`kpi-value ${previewData.skipped_rows.length > 0 ? 'text-danger' : ''}`}>{previewData.skipped_rows.length}</div>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Total Evaluated</span>
              <div className="kpi-value">{previewData.valid_rows.length + previewData.skipped_rows.length}</div>
            </div>
          </div>

          <div className="stack-sm">
            <h4 className="card-title">Summary Type Counts</h4>
            <div className="row-gap">
              {Object.entries(previewData.summary_counts).map(([type, data]) => (
                <span key={type} className="badge badge-info">
                  {type}: {data.count} ({new Intl.NumberFormat('en-US', { style: 'currency', currency: 'EGP' }).format(data.amount)})
                </span>
              ))}
            </div>
          </div>

          {previewData.skipped_rows.length > 0 && (
            <div className="stack-sm">
              <h4 className="card-title text-danger">
                <AlertTriangle size={16} /> Skipped Rows Example
              </h4>
              <div className="table-wrapper" style={{ maxHeight: '250px', overflowY: 'auto' }}>
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Row</th>
                      <th>Student ID</th>
                      <th>Error Reason</th>
                      <th>Summary Type</th>
                      <th className="num-col">Amount</th>
                    </tr>
                  </thead>
                  <tbody>
                    {previewData.skipped_rows.slice(0, 10).map((r, idx) => (
                      <tr key={idx}>
                        <td>{idx + 1}</td>
                        <td>{r.PEOPLE_ORG_ID}</td>
                        <td className="text-danger" style={{ fontWeight: 600 }}>{r['Error Reason']}</td>
                        <td>{r.SUMMARY_TYPE}</td>
                        <td className="num-col">{r.AMOUNT}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {previewData.skipped_rows.length > 10 && (
                <p className="text-muted" style={{ fontSize: '0.8rem', margin: 0 }}>
                  Showing 10 of {previewData.skipped_rows.length} errors. Export Audit Excel to view all.
                </p>
              )}
            </div>
          )}

          <button
            type="button"
            onClick={commitBatch}
            disabled={loading || previewData.valid_rows.length === 0}
            className="btn-primary btn-lg btn-block"
          >
            {loading ? <span className="spinner-small" /> : <CheckCircle size={18} />}
            Confirm &amp; Post {previewData.valid_rows.length} Transactions
          </button>
        </div>
      )}

      {commitStatus && (
        <div className="empty-state animate-fade-in">
          <div className="empty-state-icon text-success">
            <CheckCircle size={22} />
          </div>
          <h3>Batch Successfully Posted</h3>
          <p>Imported {commitStatus.imported_count} transactions.</p>
          <span className="badge badge-neutral mono" style={{ marginTop: '12px' }}>Batch ID: {commitStatus.batch_id}</span>
        </div>
      )}
    </div>
  );
}
