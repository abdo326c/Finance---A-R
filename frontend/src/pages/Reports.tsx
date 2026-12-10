import React, { useState, useMemo, useDeferredValue } from 'react';
import { FileBarChart, Download, Settings, ChevronDown, ChevronUp, AlertTriangle } from 'lucide-react';
import './Reports.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

const FORMATS = [
  "Accounting Summary",
  "Full Detailed Log",
  "Period Closing (Activity Summary)",
  "Student Academic Status Report",
];

type ReportCell = string | number | boolean | null | undefined;
type ReportRow = Record<string, ReportCell>;

interface ReportResponse {
  columns: string[];
  data: ReportRow[];
  /** Rows in the whole report; more than data.length when the view is capped. */
  total_rows?: number;
  truncated?: boolean;
  row_limit?: number;
  /** EGP totals over every row, sent when the view is capped. */
  totals?: Record<string, number>;
}

export default function Reports() {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const [loading, setLoading] = useState(false);
  const [reportData, setReportData] = useState<ReportResponse>({ columns: [], data: [] });
  const [hasGenerated, setHasGenerated] = useState(false);
  const [configOpen, setConfigOpen] = useState(true);

  // Table state
  const [sortConfig, setSortConfig] = useState<{ key: string; direction: 'asc' | 'desc' } | null>(null);
  const [columnFilters, setColumnFilters] = useState<{ [key: string]: string }>({});
  const [currentPage, setCurrentPage] = useState(1);
  const rowsPerPage = 100;

  const availableColleges = lookups.colleges;
  const availableLevels = lookups.levels || ['UG', 'PG'];
  const availableTerms = lookups.terms;
  const availableYears = lookups.years;

  // Filters
  const [format, setFormat] = useState(FORMATS[0]);
  const [colleges, setColleges] = useState<string[]>([]);
  const [levels, setLevels] = useState<string[]>([]);
  const [terms, setTerms] = useState<string[]>([]);
  const [years, setYears] = useState<number[]>([]);
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');

  const handleMultiSelect = <T,>(setter: React.Dispatch<React.SetStateAction<T[]>>, value: T) => {
    setter(prev => prev.includes(value) ? prev.filter(item => item !== value) : [...prev, value]);
  };

  const buildParams = () => {
    const params: Record<string, string | string[] | number[]> = { format };
    if (colleges.length) params.colleges = colleges;
    if (levels.length) params.levels = levels;
    if (terms.length) params.terms = terms;
    if (years.length) params.years = years;
    if (startDate) params.start_date = startDate;
    if (endDate) params.end_date = endDate;
    return params;
  };

  const serializeParams = (params: Record<string, unknown>) => {
    const searchParams = new URLSearchParams();
    for (const key in params) {
      const val = params[key];
      if (Array.isArray(val)) {
        val.forEach((item) => searchParams.append(key, String(item)));
      } else if (val !== undefined && val !== null && val !== '') {
        searchParams.append(key, String(val));
      }
    }
    return searchParams.toString();
  };

  const handleGenerate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (format === "Period Closing (Activity Summary)" && (!startDate || !endDate)) {
      toast.warning("Please select both start and end dates for Period Closing report.");
      return;
    }
    
    setLoading(true);
    setHasGenerated(true);
    
    try {
      const response = await api.get<ReportResponse>('/api/reports/generate', {
        params: buildParams(),
        paramsSerializer: serializeParams,
      });
      setReportData(response.data);
      // Auto-collapse config panel if data is found to maximize table space
      if (response.data.data.length > 0) {
        setConfigOpen(false);
      }
    } catch (error: unknown) {
      console.error("Error generating report", error);
      toast.error(getApiErrorMessage(error, 'Failed to generate report.'));
      setReportData({ columns: [], data: [] });
    } finally {
      setLoading(false);
    }
  };

  const downloadExcel = async () => {
    try {
      const response = await api.get('/api/reports/excel', {
        params: buildParams(),
        paramsSerializer: serializeParams,
        responseType: 'blob'
      });
      
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Report_${format.replace(/ /g, '_')}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.parentNode?.removeChild(link);
    } catch (error: unknown) {
      console.error("Error downloading report", error);
      toast.error(getApiErrorMessage(error, 'Failed to download Excel report.'));
    }
  };

  const formatValue = (col: string, val: ReportCell) => {
    if (typeof val === 'number') {
      if (col.toLowerCase().includes('id') || col.toLowerCase().includes('year')) {
        return val.toString();
      }
      return new Intl.NumberFormat('en-EG', { maximumFractionDigits: 2 }).format(val);
    }
    return val ?? '';
  };

  const handleSort = (col: string) => {
    let direction: 'asc' | 'desc' = 'asc';
    if (sortConfig && sortConfig.key === col && sortConfig.direction === 'asc') {
      direction = 'desc';
    }
    setSortConfig({ key: col, direction });
    setCurrentPage(1);
  };

  const handleFilterChange = (col: string, value: string) => {
    setColumnFilters(prev => ({ ...prev, [col]: value }));
    setCurrentPage(1);
  };

  const deferredFilters = useDeferredValue(columnFilters);
  const deferredSortConfig = useDeferredValue(sortConfig);

  const processedData = useMemo(() => {
    if (!reportData || !reportData.data.length) return [];
    
    // Separate TOTAL row
    const dataRows = reportData.data.filter(row => row["Student Name"] !== "TOTAL");
    const totalRow = reportData.data.find(row => row["Student Name"] === "TOTAL");

    // Filter
    const filtered = dataRows.filter(row => {
      for (const col in deferredFilters) {
        if (!deferredFilters[col]) continue;
        const cellValue = String(row[col]).toLowerCase();
        if (!cellValue.includes(deferredFilters[col].toLowerCase())) {
          return false;
        }
      }
      return true;
    });

    // Sort
    if (deferredSortConfig) {
      filtered.sort((a, b) => {
        const aVal = a[deferredSortConfig.key] ?? "";
        const bVal = b[deferredSortConfig.key] ?? "";
        
        if (aVal < bVal) return deferredSortConfig.direction === 'asc' ? -1 : 1;
        if (aVal > bVal) return deferredSortConfig.direction === 'asc' ? 1 : -1;
        return 0;
      });
    }

    if (totalRow) {
      const dynamicSubtotal: ReportRow = { ...totalRow };
      dynamicSubtotal["Student Name"] = "SUBTOTAL";
      
      // Reset numeric fields to 0
      for (const col of reportData.columns) {
        if (typeof totalRow[col] === 'number') {
          dynamicSubtotal[col] = 0;
        }
      }

      // Sum up the filtered rows
      for (const row of filtered) {
        for (const col of reportData.columns) {
          if (typeof totalRow[col] === 'number') {
            dynamicSubtotal[col] = Number(dynamicSubtotal[col] ?? 0) + (Number(row[col]) || 0);
          }
        }
      }
      filtered.push(dynamicSubtotal);
    }
    
    return filtered;
  }, [reportData, deferredFilters, deferredSortConfig]);

  // Pagination logic
  const totalRows = processedData.length > 0 && (processedData[processedData.length - 1]["Student Name"] === "SUBTOTAL" || processedData[processedData.length - 1]["Student Name"] === "TOTAL") 
    ? processedData.length - 1 
    : processedData.length;
    
  const totalPages = Math.ceil(totalRows / rowsPerPage) || 1;
  const startIndex = (currentPage - 1) * rowsPerPage;
  
  const paginatedData = useMemo(() => {
    const dataRows = processedData.slice(0, totalRows);
    const subtotalRow = processedData.length > totalRows ? processedData[processedData.length - 1] : null;
    
    const currentSlice = dataRows.slice(startIndex, startIndex + rowsPerPage);
    if (subtotalRow) {
      currentSlice.push(subtotalRow);
    }
    return currentSlice;
  }, [processedData, startIndex, totalRows]);

  return (
    <div className="page-container">
      <PageHeader
        title="Financial Management Reports"
        subtitle="Generate dynamic accounting and student reports with column filtering and Excel export."
        actions={
          <span className="badge badge-info">Reporting FX Rate: 1 USD = {lookups.usd_to_egp} EGP</span>
        }
      />

      <div className="ledger-sheet">
        <div className="ledger-toolbar" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 0, padding: '16px 20px' }}>
          <div className="rep-config-toggle" onClick={() => setConfigOpen(!configOpen)}>
            <h2 className="card-title">
              <Settings size={16} /> Report Configuration
            </h2>
            <button
              type="button"
              className="btn-icon"
              aria-label={configOpen ? 'Collapse configuration' : 'Expand configuration'}
            >
              {configOpen ? <ChevronUp size={18} /> : <ChevronDown size={18} />}
            </button>
          </div>

          {configOpen && (
            <form onSubmit={handleGenerate} className="rep-config-body">
              <div className="form-grid cols-3">
                <div className="form-group">
                  <label>Report Format</label>
                  <select value={format} onChange={e => setFormat(e.target.value)} required>
                    {FORMATS.map(f => <option key={f} value={f}>{f}</option>)}
                  </select>
                </div>

                <div className="form-group">
                  <label>Date Range (Optional)</label>
                  <div className="rep-date-row">
                    <input type="date" value={startDate} onChange={e => setStartDate(e.target.value)} />
                    <span className="rep-date-sep">to</span>
                    <input type="date" value={endDate} onChange={e => setEndDate(e.target.value)} />
                  </div>
                </div>

                <div className="form-group">
                  <label>Year</label>
                  <select
                    value={years.length > 0 ? years[0].toString() : ""}
                    onChange={e => {
                      const val = e.target.value;
                      setYears(val ? [parseInt(val)] : []);
                    }}
                  >
                    <option value="">All Years</option>
                    {availableYears.map(y => (
                      <option key={y} value={y}>{y}</option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="rep-check-groups">
                <div className="rep-check-group">
                  <span className="form-label">Colleges</span>
                  <div className="rep-check-row">
                    {availableColleges.map(c => (
                      <label key={c} className="checkbox-label">
                        <input type="checkbox" checked={colleges.includes(c)} onChange={() => handleMultiSelect(setColleges, c)} />
                        <span>{c}</span>
                      </label>
                    ))}
                  </div>
                </div>

                <div className="rep-check-group">
                  <span className="form-label">Levels</span>
                  <div className="rep-check-row">
                    {availableLevels.map(l => (
                      <label key={l} className="checkbox-label">
                        <input type="checkbox" checked={levels.includes(l)} onChange={() => handleMultiSelect(setLevels, l)} />
                        <span>{l}</span>
                      </label>
                    ))}
                  </div>
                </div>

                <div className="rep-check-group">
                  <span className="form-label">Terms</span>
                  <div className="rep-check-row">
                    {availableTerms.map(t => (
                      <label key={t} className="checkbox-label">
                        <input type="checkbox" checked={terms.includes(t)} onChange={() => handleMultiSelect(setTerms, t)} />
                        <span>{t}</span>
                      </label>
                    ))}
                  </div>
                </div>

                <button type="submit" className="btn-primary" disabled={loading}>
                  {loading ? <span className="spinner-small" /> : <FileBarChart size={16} />}
                  Generate Report
                </button>
              </div>
            </form>
          )}
        </div>

        {!hasGenerated ? (
          <div className="empty-state" style={{ border: 'none', borderRadius: 0 }}>
            <div className="empty-state-icon"><FileBarChart size={20} /></div>
            <h3>No Report Generated</h3>
            <p>Select your filters above and click Generate Report to view tabular results.</p>
          </div>
        ) : loading ? (
          <div className="empty-state" style={{ border: 'none', borderRadius: 0 }}>
            <div className="spinner-large" />
            <p>Aggregating financial data...</p>
          </div>
        ) : reportData.data.length === 0 ? (
          <div className="empty-state" style={{ border: 'none', borderRadius: 0 }}>
            <div className="empty-state-icon"><FileBarChart size={20} /></div>
            <h3>No Data Found</h3>
            <p>Your filter criteria did not match any records.</p>
          </div>
        ) : (
          <div className="animate-fade-in">
            <div className="ledger-telemetry">
              <div className="telemetry-metrics">
                <div className="telemetry-metric">
                  <span className="telemetry-label">Active Format</span>
                  <span className="telemetry-value">{format}</span>
                </div>
                <div className="telemetry-metric">
                  <span className="telemetry-label">Rows Matched</span>
                  <span className="telemetry-value numeric">
                    {totalRows.toLocaleString()}
                    {reportData.truncated && ` of ${(reportData.total_rows ?? 0).toLocaleString()}`}
                  </span>
                </div>
              </div>
              <button type="button" onClick={downloadExcel} className="btn-teal-soft btn-sm">
                <Download size={14} /> Export Excel
              </button>
            </div>

            {reportData.truncated && (
              <div className="alert alert-warning" role="status" style={{ margin: '12px 20px' }}>
                <div className="alert-body">
                  <AlertTriangle size={16} />
                  <span>
                    Showing the first {(reportData.row_limit ?? reportData.data.length).toLocaleString()} of{' '}
                    {(reportData.total_rows ?? 0).toLocaleString()} rows. Column filters and sorting apply to these rows only.
                    {reportData.totals && Object.keys(reportData.totals).length > 0 && (
                      <> All rows: {Object.entries(reportData.totals).map(([k, v]) => `${k} ${formatValue(k, v)}`).join(' · ')}.</>
                    )}{' '}
                    Narrow the filters, or use Export Excel for every row.
                  </span>
                </div>
              </div>
            )}

            <div className="table-wrapper rep-table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    {reportData.columns.map((col, i) => (
                      <th key={i} style={{ minWidth: '150px', verticalAlign: 'top' }}>
                        <div className="rep-col-sort" onClick={() => handleSort(col)}>
                          <span>{col}</span>
                          <span style={{ opacity: sortConfig?.key === col ? 1 : 0.35 }}>
                            {sortConfig?.key === col ? (sortConfig.direction === 'asc' ? '▲' : '▼') : '↕'}
                          </span>
                        </div>
                        <input
                          type="text"
                          className="rep-col-filter"
                          placeholder={`Filter ${col}...`}
                          value={columnFilters[col] || ''}
                          onChange={(e) => handleFilterChange(col, e.target.value)}
                          onClick={(e) => e.stopPropagation()}
                        />
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {paginatedData.map((row, i) => (
                    <tr key={i} className={(row["Student Name"] === "TOTAL" || row["Student Name"] === "SUBTOTAL") ? "total-row" : ""}>
                      {reportData.columns.map((col, j) => (
                        <td key={j} className={typeof row[col] === 'number' ? 'num-col numeric' : ''}>
                          {formatValue(col, row[col])}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {totalPages > 1 && (
              <div className="rep-pagination">
                <span className="rep-page-info">
                  Showing {startIndex + 1} to {Math.min(startIndex + rowsPerPage, totalRows)} of {totalRows} entries
                </span>
                <div className="row-gap">
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => setCurrentPage(p => Math.max(1, p - 1))}
                    disabled={currentPage === 1}
                  >
                    Previous
                  </button>
                  <span className="rep-page-info numeric" style={{ fontWeight: 600 }}>
                    Page {currentPage} of {totalPages}
                  </span>
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={() => setCurrentPage(p => Math.min(totalPages, p + 1))}
                    disabled={currentPage === totalPages}
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
