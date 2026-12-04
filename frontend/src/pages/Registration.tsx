import React, { useState, useCallback } from 'react';
import { UserPlus, Upload, FileSpreadsheet, Download, AlertTriangle } from 'lucide-react';
import './Registration.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';

export default function Registration() {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const [activeTab, setActiveTab] = useState<'manual'|'bulk'>('manual');
  const colleges = lookups.colleges;

  const showFlash = useCallback((msg: string, type: 'success'|'error') => {
    if (type === 'error') toast.error(msg);
    else toast.success(msg);
  }, [toast]);

  return (
    <div className="page-container registration-container">
      <header className="page-header">
        <h1 className="page-title"><UserPlus size={28} /> Student Registration</h1>
        <p className="page-subtitle">Register new students individually or via bulk Excel upload.</p>
      </header>

      <div className="tabs-container">
        <button className={`tab-btn ${activeTab === 'manual' ? 'active' : ''}`} onClick={() => setActiveTab('manual')}>Manual Entry</button>
        <button className={`tab-btn ${activeTab === 'bulk' ? 'active' : ''}`} onClick={() => setActiveTab('bulk')}>Bulk Upload (Excel)</button>
      </div>

      <div className="tab-content glass-panel">
        {activeTab === 'manual' && <ManualEntryTab colleges={colleges} showFlash={showFlash} />}
        {activeTab === 'bulk' && <BulkUploadTab showFlash={showFlash} />}
      </div>
    </div>
  );
}

function ManualEntryTab({ colleges, showFlash }: { colleges: string[], showFlash: (m: string, t: 'success'|'error') => void }) {
  const [formData, setFormData] = useState({
    id: '',
    name: '',
    college: '',
    program: '',
    price_per_hr: '',
    email: '',
    mobile: '',
    national_id: '',
    nationality: 'Egyptian',
    birth_date: '',
    admit_year: new Date().getFullYear().toString()
  });
  const [submitting, setSubmitting] = useState(false);

  const selectedCollege = formData.college || colleges[0] || '';

  const handleChange = (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const { name, value } = e.target;
    setFormData(prev => ({ ...prev, [name]: value }));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    
    try {
      await api.post('/api/registration', {
        id: Number(formData.id),
        name: formData.name,
        college: selectedCollege,
        program: formData.program || null,
        price_per_hr: Number(formData.price_per_hr),
        email: formData.email || null,
        mobile: formData.mobile || null,
        national_id: formData.national_id || null,
        nationality: formData.nationality,
        birth_date: formData.birth_date || null,
        admit_year: Number(formData.admit_year)
      });
      
      showFlash(`Student ${formData.name} registered successfully!`, 'success');
      setFormData({
        id: '', name: '', college: colleges[0] || '', program: '', price_per_hr: '',
        email: '', mobile: '', national_id: '', nationality: 'Egyptian', birth_date: '', admit_year: new Date().getFullYear().toString()
      });
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Registration failed'), 'error');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="manual-entry-tab">
      <form className="registration-form" onSubmit={handleSubmit}>
        <div className="form-row">
          <div className="form-group flex-1">
            <label>Student ID *</label>
            <input type="number" name="id" required placeholder="e.g. 26100123" value={formData.id} onChange={handleChange} />
          </div>
          <div className="form-group flex-2">
            <label>Full Name *</label>
            <input type="text" name="name" required value={formData.name} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>College *</label>
            <select name="college" required value={selectedCollege} onChange={handleChange}>
              <option value="">Select College</option>
              {colleges.map(c => <option key={c} value={c}>{c}</option>)}
            </select>
          </div>
        </div>

        <div className="form-row">
          <div className="form-group flex-1">
            <label>Program</label>
            <input type="text" name="program" value={formData.program} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>Price / Credit Hour (EGP) *</label>
            <input type="number" name="price_per_hr" required min="0" step="100" value={formData.price_per_hr} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>University Email</label>
            <input type="email" name="email" value={formData.email} onChange={handleChange} />
          </div>
        </div>

        <div className="form-row">
          <div className="form-group flex-1">
            <label>Mobile</label>
            <input type="text" name="mobile" value={formData.mobile} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>National ID</label>
            <input type="text" name="national_id" value={formData.national_id} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>Nationality</label>
            <input type="text" name="nationality" value={formData.nationality} onChange={handleChange} />
          </div>
        </div>

        <div className="form-row">
          <div className="form-group flex-1">
            <label>Birth Date</label>
            <input type="date" name="birth_date" value={formData.birth_date} onChange={handleChange} />
          </div>
          <div className="form-group flex-1">
            <label>Admit Year *</label>
            <input type="number" name="admit_year" required value={formData.admit_year} onChange={handleChange} />
          </div>
        </div>

        <div className="form-actions mt-4">
          <button type="submit" className="btn-primary" disabled={submitting}>
            {submitting ? <div className="spinner-small"></div> : <UserPlus size={18} />} Register Student
          </button>
        </div>
      </form>
    </div>
  );
}

const BULK_REG_TYPES = [
  "New Students Registration",
  "Bulk Academic Status",
  "Bulk Financial Status",
  "Bulk Siblings",
  "Bulk Sponsors"
];

function BulkUploadTab({ showFlash }: { showFlash: (m: string, t: 'success'|'error') => void }) {
  const [bType, setBType] = useState(BULK_REG_TYPES[0]);
  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [failedRows, setFailedRows] = useState<Array<Record<string, unknown>>>([]);

  const handleDownloadTemplate = async () => {
    if (bType === "New Students Registration") {
      // Generate dummy CSV template for student registration
      const headers = ["ID", "Name", "College", "Program", "Price Per Hr", "Email", "Mobile", "National ID", "Nationality", "Admit Year", "Birth Date"];
      const example = ["26100123", "Ahmed Ali", "ENG", "Computer Eng", "4600.0", "ahmed@nu.edu.eg", "01000000000", "29901010000000", "Egyptian", new Date().getFullYear().toString(), "2005-01-01"];
      
      const csv = [headers.join(','), example.map(x => `"${x}"`).join(',')].join('\n');
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", "Template_Students.csv");
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    } else {
      // Download from bulk templates endpoint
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
        showFlash('Failed to download template.', 'error');
      }
    }
  };

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file) return;

    setUploading(true);
    setFailedRows([]);
    const formData = new FormData();
    formData.append('file', file);

    try {
      if (bType === "New Students Registration") {
        const res = await api.post('/api/registration/bulk', formData, {
          headers: { 'Content-Type': 'multipart/form-data' }
        });
        showFlash(res.data.message, res.data.failed_count === 0 ? 'success' : 'error');
        if (res.data.failed_rows?.length > 0) setFailedRows(res.data.failed_rows);
      } else {
        formData.append('b_type', bType);
        const res = await api.post('/api/bulk/upload', formData, {
          headers: { 'Content-Type': 'multipart/form-data' }
        });
        const success = res.data.success_count;
        const failed = res.data.failed_count;
        showFlash(`Batch complete: ${success} successful, ${failed} failed.`, failed === 0 ? 'success' : 'error');
        if (res.data.failed_rows?.length > 0) setFailedRows(res.data.failed_rows);
      }
      
      setFile(null);
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Upload failed'), 'error');
    } finally {
      setUploading(false);
    }
  };
  return (
    <div className="bulk-upload-tab">
      <div className="upload-container">
        
        <div className="type-selector mb-4" style={{ display: 'flex', flexWrap: 'wrap', gap: '12px', background: 'var(--surface-hover)', padding: '16px', borderRadius: '8px' }}>
          {BULK_REG_TYPES.map(type => (
            <label key={type} className={`type-radio ${bType === type ? 'active' : ''}`} style={{
              display: 'flex', alignItems: 'center', gap: '8px', padding: '8px 16px', background: bType === type ? 'var(--primary-color)' : 'transparent', color: bType === type ? '#fff' : 'var(--text-primary)', borderRadius: '20px', cursor: 'pointer', border: '1px solid var(--border-color)'
            }}>
              <input 
                type="radio" 
                name="bulkRegType" 
                value={type} 
                checked={bType === type}
                onChange={(e) => setBType(e.target.value)} 
                style={{ display: 'none' }}
              />
              {type}
            </label>
          ))}
        </div>

        <div className="template-section mb-4">
          <p className="text-secondary mb-2">Download the template and fill it with data. Ensure codes match the system lookups exactly.</p>
          <button className="btn-secondary" onClick={handleDownloadTemplate}><FileSpreadsheet size={18} /> Download Template</button>
        </div>
        
        <form className="upload-form-box" onSubmit={handleUpload}>
          <div className="file-drop-area">
            <Upload size={48} className="upload-icon" />
            <h3>Select Excel File</h3>
            <p className="text-secondary">Supported format: .xlsx</p>
            <input 
              type="file" 
              accept=".xlsx, .xls" 
              className="file-input-overlay"
              onChange={e => setFile(e.target.files?.[0] || null)}
            />
            {file && <div className="selected-file mt-2 text-success">Selected: {file.name}</div>}
          </div>
          <button type="submit" className="btn-primary mt-4 w-100" disabled={!file || uploading}>
            {uploading ? <div className="spinner-small"></div> : 'Process Bulk Upload'}
          </button>
        </form>

        {failedRows.length > 0 && (
          <div className="failed-rows mt-4">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px', gap: '10px', flexWrap: 'wrap' }}>
              <h4 className="text-danger" style={{ margin: 0, display: 'flex', alignItems: 'center', gap: '8px' }}>
                <AlertTriangle size={18} /> {failedRows.length} rows failed to import:
              </h4>
              <button
                type="button"
                className="btn-secondary"
                onClick={() => downloadRowsAsExcel(failedRows, `Failed_${bType.replace(/ /g, '_')}.xlsx`)}
              >
                <Download size={15} /> Download Failed Rows (.xlsx)
              </button>
            </div>
            <div className="table-responsive">
              <table className="failed-table">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Name</th>
                    <th>Error Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {failedRows.map((r, i) => (
                    <tr key={i}>
                      <td>{String(r.ID ?? r['Student ID'] ?? '')}</td>
                      <td>{String(r.Name ?? '')}</td>
                      <td className="text-danger">{String(r["Error Reason"] ?? '')}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
