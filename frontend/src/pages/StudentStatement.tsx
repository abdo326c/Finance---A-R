import React, { useState, useEffect, useCallback } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Search, Download, FileText } from 'lucide-react';
import './StudentStatement.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import StudentAutocomplete from '../components/StudentAutocomplete';

interface Transaction {
  "Student ID": number;
  "Name": string;
  "College": string;
  "Ref No": string;
  "Date": string;
  "Term": string;
  "Year": number;
  "Type": string;
  "Description": string;
  "Debit": number;
  "Credit": number;
}

export default function StudentStatement() {
  const [searchParams] = useSearchParams();
  const initialSid = searchParams.get('sid') || '';
  const { lookups } = useLookups();
  const { toast } = useToast();

  const [loading, setLoading] = useState(false);
  const [transactions, setTransactions] = useState<Transaction[]>([]);
  const [metrics, setMetrics] = useState({ total_debit: 0, total_credit: 0, net_balance: 0 });
  const [hasSearched, setHasSearched] = useState(false);

  // Form State
  const [sid, setSid] = useState(initialSid);
  const [sysRef, setSysRef] = useState('');
  const [bankRef, setBankRef] = useState('');
  const [term, setTerm] = useState('');
  const [year, setYear] = useState('');

  const buildParams = useCallback(() => {
    const params: Record<string, string> = {};
    if (sid) params.sid = sid;
    if (sysRef) params.sys = sysRef;
    if (bankRef) params.bank = bankRef;
    if (term) params.terms = term;
    if (year) params.years = year;
    return params;
  }, [sid, sysRef, bankRef, term, year]);

  const executeSearch = useCallback(async () => {
    setLoading(true);
    setHasSearched(true);
    
    try {
      const response = await api.get('/api/statement/search', {
        params: buildParams(),
      });
      
      setTransactions(response.data.transactions);
      setMetrics(response.data.metrics);
    } catch (error: unknown) {
      console.error("Error fetching statement", error);
      setTransactions([]);
      toast.error(getApiErrorMessage(error, 'Failed to load statement transactions.'));
    } finally {
      setLoading(false);
    }
  }, [buildParams, toast]);

  useEffect(() => {
    const delayDebounceFn = setTimeout(() => {
      if (sid.length >= 2 || sysRef.length >= 3 || bankRef.length >= 3) {
        void executeSearch();
      } else if (!sid && !sysRef && !bankRef && hasSearched) {
        setTransactions([]);
        setMetrics({ total_debit: 0, total_credit: 0, net_balance: 0 });
      }
    }, 400);
    return () => clearTimeout(delayDebounceFn);
  }, [sid, sysRef, bankRef, term, year, hasSearched, executeSearch]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (sid || sysRef || bankRef) {
      executeSearch();
    }
  };

  const downloadFile = async (type: 'pdf' | 'excel') => {
    try {
      const response = await api.get(`/api/statement/${type}`, {
        params: buildParams(),
        responseType: 'blob'
      });
      
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Statement_${sid || 'Search'}.${type === 'excel' ? 'xlsx' : 'pdf'}`);
      document.body.appendChild(link);
      link.click();
      link.parentNode?.removeChild(link);
    } catch (error: unknown) {
      toast.error(getApiErrorMessage(error, `Failed to download ${type.toUpperCase()} statement.`));
    }
  };

  const formatCurrency = (value: number) => {
    return new Intl.NumberFormat('en-EG', { style: 'currency', currency: 'EGP', maximumFractionDigits: 2 }).format(value);
  };

  const getBadgeClass = (type: string) => {
    const t = type.toLowerCase();
    if (t.includes('invoice')) return 'invoice';
    if (t.includes('payment') || t.includes('receipt')) return 'payment-receipt';
    if (t.includes('discount') || t.includes('scholarship')) return 'discount';
    return 'other-fees';
  };

  return (
    <div className="statement-container">
      <header className="page-header">
        <h1 className="page-title">Statement of Account</h1>
        <p className="page-subtitle">Search and generate financial statements for students or global transactions.</p>
      </header>

      <form onSubmit={handleSearchSubmit} className="search-form glass-panel animate-fade-in">
        <div className="search-grid">
          <div className="input-group">
            <label>Student (ID or Name)</label>
            <StudentAutocomplete
              value={sid}
              onChange={setSid}
              placeholder="Search student ID or name..."
            />
          </div>
          <div className="input-group">
            <label>System Ref No</label>
            <input type="text" value={sysRef} onChange={e => setSysRef(e.target.value)} placeholder="e.g. INV-004751" />
          </div>
          <div className="input-group">
            <label>Bank Ref / Desc</label>
            <input type="text" value={bankRef} onChange={e => setBankRef(e.target.value)} placeholder="e.g. CIB or 12345" />
          </div>
          <div className="input-group">
            <label>Term</label>
            <select value={term} onChange={e => setTerm(e.target.value)}>
              <option value="">All Terms</option>
              {lookups.terms.map(t => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="input-group">
            <label>Year</label>
            <select value={year} onChange={e => setYear(e.target.value)}>
              <option value="">All Years</option>
              {lookups.years.map(y => <option key={y} value={String(y)}>{y}</option>)}
            </select>
          </div>
        </div>
        
        <div className="form-actions">
          <button type="submit" className="btn-search" disabled={loading || (!sid && !sysRef && !bankRef)}>
            {loading ? <div className="spinner-small"></div> : <Search size={18} />}
            Search Transactions
          </button>
        </div>
      </form>

      {hasSearched && !loading && transactions.length === 0 && (
        <div className="empty-state glass-panel animate-fade-in">
          <p>No transactions found matching your criteria.</p>
        </div>
      )}

      {transactions.length > 0 && (
        <div className="results-section animate-fade-in">
          {sid && (
            <div className="metrics-row">
              <div className="metric-box glass-panel">
                <p>Total Debit</p>
                <h3 style={{color: '#dc2626', fontWeight: 800}}>{formatCurrency(metrics.total_debit)}</h3>
              </div>
              <div className="metric-box glass-panel">
                <p>Total Credit</p>
                <h3 style={{color: '#059669', fontWeight: 800}}>{formatCurrency(metrics.total_credit)}</h3>
              </div>
              <div className="metric-box glass-panel highlight">
                <p>Net Balance Due</p>
                <h3 style={{fontWeight: 800}}>{formatCurrency(metrics.net_balance)}</h3>
              </div>
              
              <div className="action-buttons">
                <button onClick={() => downloadFile('pdf')} className="btn-download pdf">
                  <FileText size={18} /> Download PDF
                </button>
                <button onClick={() => downloadFile('excel')} className="btn-download excel">
                  <Download size={18} /> Download Excel
                </button>
              </div>
            </div>
          )}

          <div className="table-container glass-panel">
            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Ref No</th>
                    <th>Term/Yr</th>
                    <th>Type</th>
                    <th>Description</th>
                    <th className="text-right">Debit</th>
                    <th className="text-right">Credit</th>
                  </tr>
                </thead>
                <tbody>
                  {transactions.map((t, idx) => (
                    <tr key={idx}>
                      <td>{t.Date}</td>
                      <td><strong>{t['Ref No']}</strong></td>
                      <td>{t.Term} {t.Year}</td>
                      <td><span className={`badge ${getBadgeClass(t.Type)}`}>{t.Type}</span></td>
                      <td>{t.Description}</td>
                      <td className="text-right" style={{color: t.Debit > 0 ? '#dc2626' : '', fontWeight: t.Debit > 0 ? 700 : 'normal'}}>
                        {t.Debit > 0 ? formatCurrency(t.Debit) : '—'}
                      </td>
                      <td className="text-right" style={{color: t.Credit > 0 ? '#059669' : '', fontWeight: t.Credit > 0 ? 700 : 'normal'}}>
                        {t.Credit > 0 ? formatCurrency(t.Credit) : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
