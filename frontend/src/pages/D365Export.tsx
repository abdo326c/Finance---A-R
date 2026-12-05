import React, { useState } from 'react';
import axios from 'axios';
import { DownloadCloud, Settings, Calendar, Hash, FileSpreadsheet, AlertTriangle, Info, BookOpen } from 'lucide-react';
import './D365Export.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import PageHeader from '../components/PageHeader';

export default function D365Export() {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const terms = lookups.terms;
  const years = lookups.years;
  
  const [termSel, setTermSel] = useState('');
  const [yearSel, setYearSel] = useState('');
  const term = termSel || terms[1] || terms[0] || '';
  const year = yearSel || (years[0] ? years[0].toString() : '');
  const [txTypeFilter, setTxTypeFilter] = useState('All (Tuition Invoices & Discounts)');
  
  // Routing settings
  const [revenueAccount, setRevenueAccount] = useState('4101004');
  const [discountAccount, setDiscountAccount] = useState('5201005');
  const [postingProfile, setPostingProfile] = useState('STD');
  const [currencyCode, setCurrencyCode] = useState('EGP');
  
  // Dates and references
  const [invoiceDate, setInvoiceDate] = useState(new Date().toISOString().split('T')[0]);
  const [dueDate, setDueDate] = useState(new Date().toISOString().split('T')[0]);
  const [lastFti, setLastFti] = useState('FTI-0012133');
  const [customerRef, setCustomerRef] = useState('');
  
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');

  const handleExport = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!lastFti || !lastFti.includes('-')) {
      setErrorMsg("Please enter a valid Last FTI Number containing a hyphen (e.g. FTI-0012133).");
      return;
    }
    
    setLoading(true);
    setErrorMsg('');
    try {
      const params = new URLSearchParams();
      params.append('term', term);
      params.append('year', year);
      params.append('tx_type_filter', txTypeFilter);
      params.append('last_fti', lastFti);
      params.append('invoice_date', invoiceDate);
      params.append('due_date', dueDate);
      if (revenueAccount) params.append('revenue_account', revenueAccount);
      if (discountAccount) params.append('discount_account', discountAccount);
      params.append('posting_profile', postingProfile);
      params.append('currency_code', currencyCode);
      if (customerRef) params.append('customer_ref', customerRef);

      const response = await api.get(`/api/d365/export?${params.toString()}`, {
        responseType: 'blob'
      });
      
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `Customer_free_text_invoice_${new Date().toISOString().split('T')[0]}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
      toast.success('D365 FTI Excel exported successfully!');
      
    } catch (error: unknown) {
      if (axios.isAxiosError(error) && error.response && error.response.data instanceof Blob) {
        const text = await error.response.data.text();
        try {
          const json = JSON.parse(text);
          const msg = json.detail || "Export failed.";
          setErrorMsg(msg);
          toast.error(msg);
        } catch {
          setErrorMsg("Export failed.");
          toast.error("Export failed.");
        }
      } else {
        setErrorMsg("Failed to connect to the server.");
        toast.error("Failed to connect to the server.");
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="page-container">
      <PageHeader
        title="Dynamics 365 FTI Export"
        subtitle="Extract financial transactions in a format ready for direct upload as a Free Text Invoice."
      />

      <div className="d365-grid">
        <form className="card stack-lg" onSubmit={handleExport}>
          {errorMsg && (
            <div className="alert alert-danger" style={{ marginBottom: 0 }}>
              <div className="alert-body"><AlertTriangle size={16} /><span>{errorMsg}</span></div>
            </div>
          )}

          <div className="stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Settings size={16} /> Basic Filters</h3>
            </div>
            <div className="form-grid cols-3">
              <div className="form-group">
                <label>Term</label>
                <select value={term} onChange={e => setTermSel(e.target.value)} required>
                  {terms.map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Year</label>
                <select value={year} onChange={e => setYearSel(e.target.value)} required>
                  {years.map(y => <option key={y} value={y}>{y}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Transaction Type</label>
                <select value={txTypeFilter} onChange={e => setTxTypeFilter(e.target.value)}>
                  <option>All (Tuition Invoices & Discounts)</option>
                  <option>Tuition Invoices Only</option>
                  <option>Discounts Only (Scholarships)</option>
                  <option>Other Fees Only</option>
                  <option>Adjustments Only</option>
                </select>
              </div>
            </div>
          </div>

          <div className="stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><FileSpreadsheet size={16} /> Accounting Routing Settings</h3>
            </div>
            <div className="form-grid cols-2">
              {(txTypeFilter === 'All (Tuition Invoices & Discounts)' || txTypeFilter === 'Tuition Invoices Only') && (
                <div className="form-group">
                  <label>Tuition Revenue Ledger Account</label>
                  <input
                    type="text"
                    value={revenueAccount}
                    onChange={e => setRevenueAccount(e.target.value)}
                    required
                  />
                </div>
              )}
              {(txTypeFilter === 'All (Tuition Invoices & Discounts)' || txTypeFilter === 'Discounts Only (Scholarships)') && (
                <div className="form-group">
                  <label>Discount Ledger Account</label>
                  <input
                    type="text"
                    value={discountAccount}
                    onChange={e => setDiscountAccount(e.target.value)}
                    required
                  />
                </div>
              )}
              <div className="form-group">
                <label>Posting Profile</label>
                <input type="text" value={postingProfile} onChange={e => setPostingProfile(e.target.value)} required />
              </div>
              <div className="form-group">
                <label>Fallback Currency</label>
                <input type="text" value={currencyCode} onChange={e => setCurrencyCode(e.target.value)} required />
                <small className="text-muted">Each line uses its own transaction currency; this is only used if one is missing.</small>
              </div>
            </div>

            {(txTypeFilter === 'Other Fees Only' || txTypeFilter === 'Adjustments Only') && (
              <div className="alert alert-info" style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  <Info size={16} />
                  <div>
                    <b>Important Note:</b> These vary in nature and require different ledger accounts. The Ledger Account column will be left blank in the generated file, allowing you to fill it manually based on the Description of each transaction.
                  </div>
                </div>
              </div>
            )}
          </div>

          <div className="stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Calendar size={16} /> Invoice &amp; Due Dates</h3>
            </div>
            <div className="form-grid cols-2">
              <div className="form-group">
                <label>Invoice Date</label>
                <input type="date" value={invoiceDate} onChange={e => setInvoiceDate(e.target.value)} required />
              </div>
              <div className="form-group">
                <label>Due Date</label>
                <input type="date" value={dueDate} onChange={e => setDueDate(e.target.value)} required />
              </div>
            </div>
          </div>

          <div className="stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Hash size={16} /> Invoice Numbering &amp; References</h3>
            </div>
            <div className="form-grid cols-2">
              <div className="form-group">
                <label>Last D365 FTI Number *</label>
                <input type="text" value={lastFti} onChange={e => setLastFti(e.target.value)} required placeholder="e.g. FTI-0012133" />
              </div>
              <div className="form-group">
                <label>Customer Reference (Optional)</label>
                <input type="text" value={customerRef} onChange={e => setCustomerRef(e.target.value)} />
              </div>
            </div>
          </div>

          <button type="submit" disabled={loading} className="btn-primary btn-lg btn-block">
            {loading ? <span className="spinner-small" /> : <DownloadCloud size={18} />}
            Generate D365 Template
          </button>
        </form>

        <div className="card stack-md d365-sidebar">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title"><BookOpen size={16} /> How FTI Export Works</h3>
          </div>
          <p className="text-muted" style={{ margin: 0, fontSize: '0.85rem', lineHeight: 1.5 }}>
            The <b>Free Text Invoice (FTI)</b> export creates an Excel document specifically formatted for the Microsoft Dynamics 365 Data Management workspace.
          </p>
          <div className="d365-step">
            <div className="d365-step-num">1</div>
            <div>
              <strong>Filter Transactions</strong>
              <p>Select the Academic Term and Year. Ensure you have run all bulk tuitions and discounts first.</p>
            </div>
          </div>
          <div className="d365-step">
            <div className="d365-step-num">2</div>
            <div>
              <strong>Verify Ledger Rules</strong>
              <p>Confirm the standard revenue and discount chart of account numbers. Dimensions are derived dynamically from student records.</p>
            </div>
          </div>
          <div className="d365-step">
            <div className="d365-step-num">3</div>
            <div>
              <strong>Set the Sequence</strong>
              <p>Check Dynamics 365 for your latest FTI ID. Enter it, and the system will automatically sequence upwards from there.</p>
            </div>
          </div>
          <div className="d365-step">
            <div className="d365-step-num">4</div>
            <div>
              <strong>Generate &amp; Upload</strong>
              <p>Download the .xlsx file and upload it into D365 via the Data Management import project &ldquo;Customer free text invoice&rdquo;.</p>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
