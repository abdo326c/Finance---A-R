import React, { useState } from 'react';
import Papa from 'papaparse';
import { UploadCloud, CheckCircle, AlertTriangle, Download } from 'lucide-react';
import * as XLSX from 'xlsx';
import { api } from '../utils/api';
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
        headers: { 'Content-Type': 'multipart/form-data' }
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
    XLSX.writeFile(wb, `PC_Audit_Preview_${new Date().getTime()}.xlsx`);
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
      });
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
    <div className="power-campus-sync">
      <div className="glass-panel" style={{ padding: '20px', marginBottom: '20px' }}>
        <h3>1. Select File & Filters</h3>
        
        <div className="file-input-wrapper" style={{ margin: '20px 0' }}>
          <input 
            type="file" 
            accept=".csv" 
            onChange={handleFileDrop} 
            className="file-input"
            id="pc-file"
          />
          <label htmlFor="pc-file" className="file-label">
            <UploadCloud size={24} />
            <span>{file ? file.name : "Click to select Power Campus .csv export"}</span>
          </label>
        </div>

        {file && (
          <div className="filters-grid" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '15px', marginTop: '20px' }}>
            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Year</label>
              <select value={filters.year} onChange={e => handleFilterChange('year', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }}>
                <option value="">All Years</option>
                {dynamicOptions.years.map(y => <option key={y} value={y}>{y}</option>)}
              </select>
            </div>
            
            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Term</label>
              <select value={filters.term} onChange={e => handleFilterChange('term', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }}>
                <option value="">All Terms</option>
                {dynamicOptions.terms.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Charge/Credit Type</label>
              <select value={filters.chargeType} onChange={e => handleFilterChange('chargeType', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }}>
                <option value="">All Types</option>
                {dynamicOptions.chargeTypes.map(c => <option key={c} value={c}>{c === 'C' ? 'Charge (C)' : c === 'R' ? 'Receipt (R)' : c === 'D' ? 'Discount (D)' : c}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Summary Type</label>
              <select value={filters.summaryType} onChange={e => handleFilterChange('summaryType', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }}>
                <option value="">All Summary Types</option>
                {dynamicOptions.summaryTypes.map(s => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Charge Code</label>
              <select value={filters.chargeCode} onChange={e => handleFilterChange('chargeCode', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }}>
                <option value="">All Codes</option>
                {dynamicOptions.chargeCodes.map(c => <option key={c} value={c}>{c}</option>)}
              </select>
            </div>

            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>Start Date</label>
              <input type="date" value={filters.startDate} onChange={e => handleFilterChange('startDate', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }} />
            </div>

            <div className="form-group">
              <label style={{ display: 'block', marginBottom: '5px' }}>End Date</label>
              <input type="date" value={filters.endDate} onChange={e => handleFilterChange('endDate', e.target.value)} style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid var(--border-color)', background: 'var(--surface-color)', color: 'var(--text-primary)' }} />
            </div>
          </div>
        )}

        <button 
          onClick={generatePreview} 
          disabled={!file || loading} 
          className="btn-secondary" 
          style={{ marginTop: '20px', width: '100%', padding: '12px' }}
        >
          {loading && !previewData && !commitStatus ? <div className="spinner-small" style={{display: 'inline-block', marginRight: '10px'}}></div> : null}
          {loading && !previewData && !commitStatus ? 'Parsing & Validating...' : 'Generate Audit Preview'}
        </button>

        {errorMsg && (
          <div className="error-alert" style={{ marginTop: '15px' }}>
            <AlertTriangle size={20} style={{marginRight: '10px', verticalAlign: 'middle'}}/>
            <span>{errorMsg}</span>
          </div>
        )}
      </div>

      {previewData && (
        <div className="glass-panel animate-fade-in" style={{ padding: '20px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
            <h3>2. Preview & Audit</h3>
            <button onClick={exportAuditExcel} className="btn-secondary" style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <Download size={16} /> Export Audit Excel
            </button>
          </div>

          <div style={{ display: 'flex', gap: '20px', marginBottom: '20px', flexWrap: 'wrap' }}>
            <div style={{ flex: '1 1 200px', padding: '15px', background: 'rgba(16, 185, 129, 0.1)', borderRadius: '8px', border: '1px solid rgba(16, 185, 129, 0.2)' }}>
              <h4 style={{ color: '#059669', margin: 0 }}>Valid Rows</h4>
              <p style={{ fontSize: '24px', fontWeight: 'bold', margin: '5px 0 0 0', color: '#059669' }}>{previewData.valid_rows.length}</p>
            </div>
            <div style={{ flex: '1 1 200px', padding: '15px', background: 'rgba(239, 68, 68, 0.1)', borderRadius: '8px', border: '1px solid rgba(239, 68, 68, 0.2)' }}>
              <h4 style={{ color: '#dc2626', margin: 0 }}>Skipped / Errors</h4>
              <p style={{ fontSize: '24px', fontWeight: 'bold', margin: '5px 0 0 0', color: '#dc2626' }}>{previewData.skipped_rows.length}</p>
            </div>
            <div style={{ flex: '1 1 200px', padding: '15px', background: 'var(--surface-color)', borderRadius: '8px', border: '1px solid var(--border-color)' }}>
              <h4 style={{ margin: 0 }}>Total Evaluated</h4>
              <p style={{ fontSize: '24px', fontWeight: 'bold', margin: '5px 0 0 0' }}>{previewData.valid_rows.length + previewData.skipped_rows.length}</p>
            </div>
          </div>

          <div style={{ marginBottom: '20px', padding: '15px', background: 'var(--surface-color)', borderRadius: '8px', border: '1px solid var(--border-color)' }}>
            <h4 style={{margin: '0 0 10px 0'}}>Summary Type Counts</h4>
            <div style={{ display: 'flex', gap: '15px', flexWrap: 'wrap' }}>
              {Object.entries(previewData.summary_counts).map(([type, data]) => (
                <span key={type} style={{ padding: '6px 12px', background: 'var(--primary-transparent)', color: 'var(--primary-color)', borderRadius: '15px', fontSize: '0.85rem', fontWeight: 600 }}>
                  {type}: {data.count} ({new Intl.NumberFormat('en-US', { style: 'currency', currency: 'EGP' }).format(data.amount)})
                </span>
              ))}
            </div>
          </div>

          {previewData.skipped_rows.length > 0 && (
            <div style={{ marginBottom: '20px' }}>
              <h4 style={{ color: 'var(--danger)', marginBottom: '10px', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <AlertTriangle size={18} /> Skipped Rows Example
              </h4>
              <div className="table-responsive" style={{ maxHeight: '250px', overflowY: 'auto' }}>
                <table className="modern-table">
                  <thead>
                    <tr>
                      <th>Row</th>
                      <th>Student ID</th>
                      <th>Error Reason</th>
                      <th>Summary Type</th>
                      <th>Amount</th>
                    </tr>
                  </thead>
                  <tbody>
                    {previewData.skipped_rows.slice(0, 10).map((r, idx) => (
                      <tr key={idx}>
                        <td>{idx + 1}</td>
                        <td>{r.PEOPLE_ORG_ID}</td>
                        <td style={{ color: '#dc2626', fontWeight: 600 }}>{r['Error Reason']}</td>
                        <td>{r.SUMMARY_TYPE}</td>
                        <td>{r.AMOUNT}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {previewData.skipped_rows.length > 10 && <p style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', marginTop: '8px' }}>Showing 10 of {previewData.skipped_rows.length} errors. Export Audit Excel to view all.</p>}
            </div>
          )}

          <button 
            onClick={commitBatch} 
            disabled={loading || previewData.valid_rows.length === 0} 
            className="btn-primary" 
            style={{ width: '100%', padding: '16px', fontSize: '1.1rem', display: 'flex', justifyContent: 'center', alignItems: 'center', gap: '10px' }}
          >
            {loading ? <div className="spinner-small"></div> : <CheckCircle size={22} />} 
            Confirm & Post {previewData.valid_rows.length} Transactions
          </button>
        </div>
      )}

      {commitStatus && (
        <div className="glass-panel animate-fade-in" style={{ padding: '40px', textAlign: 'center', marginTop: '20px' }}>
          <CheckCircle size={56} color="#10B981" style={{ margin: '0 auto 20px' }} />
          <h2 style={{ color: '#10B981', marginBottom: '15px' }}>Batch Successfully Posted!</h2>
          <p style={{ fontSize: '1.2rem', marginBottom: '10px' }}>Imported {commitStatus.imported_count} transactions.</p>
          <p style={{ color: 'var(--text-secondary)', fontFamily: 'monospace', background: 'var(--surface-color)', display: 'inline-block', padding: '8px 12px', borderRadius: '6px' }}>Batch ID: {commitStatus.batch_id}</p>
        </div>
      )}
    </div>
  );
}
