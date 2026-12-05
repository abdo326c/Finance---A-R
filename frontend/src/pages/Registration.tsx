import React, { useState, useCallback } from 'react';
import { UserPlus, Upload, FileSpreadsheet, Download, AlertTriangle } from 'lucide-react';
import './Registration.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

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
    <div className="page-container">
      <PageHeader
        title="Student Registration"
        subtitle="Register new students individually or via bulk Excel upload."
      />

      <div className="tabs">
        <button type="button" className={`tab-btn ${activeTab === 'manual' ? 'active' : ''}`} onClick={() => setActiveTab('manual')}>Manual Entry</button>
        <button type="button" className={`tab-btn ${activeTab === 'bulk' ? 'active' : ''}`} onClick={() => setActiveTab('bulk')}>Bulk Upload (Excel)</button>
      </div>

      <div className="card">
        {activeTab === 'manual' && <ManualEntryTab colleges={colleges} defaultAdmitYear={lookups.active_tx_year} showFlash={showFlash} />}
        {activeTab === 'bulk' && <BulkUploadTab showFlash={showFlash} />}
      </div>
    </div>
  );
}

function ManualEntryTab({ colleges, defaultAdmitYear, showFlash }: { colleges: string[], defaultAdmitYear: number, showFlash: (m: string, t: 'success'|'error') => void }) {
  const [formData, setFormData] = useState({
    id: '',
    name: '',
    level: 'UG',
    arabic_name: '',
    college: '',
    program: '',
    price_per_hr: '',
    use_custom_rate: false,
    email: '',
    personal_email: '',
    mobile: '',
    national_id: '',
    nationality: 'Egyptian',
    birth_date: '',
    admit_year: String(defaultAdmitYear || new Date().getFullYear()),
    guardian_name: '',
    guardian_mobile: ''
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
        level: formData.level || 'UG',
        arabic_name: formData.arabic_name || null,
        college: selectedCollege,
        program: formData.program || null,
        price_per_hr: formData.price_per_hr ? Number(formData.price_per_hr) : 0,
        use_custom_rate: formData.use_custom_rate,
        email: formData.email || null,
        personal_email: formData.personal_email || null,
        mobile: formData.mobile || null,
        national_id: formData.national_id || null,
        nationality: formData.nationality,
        birth_date: formData.birth_date || null,
        admit_year: Number(formData.admit_year),
        guardian_name: formData.guardian_name || null,
        guardian_mobile: formData.guardian_mobile || null
      });
      
      showFlash(`Student ${formData.name} registered successfully!`, 'success');
      setFormData({
        id: '', name: '', level: 'UG', arabic_name: '', college: colleges[0] || '', program: '', price_per_hr: '', use_custom_rate: false,
        email: '', personal_email: '', mobile: '', national_id: '', nationality: 'Egyptian', birth_date: '',
        admit_year: String(defaultAdmitYear || new Date().getFullYear()), guardian_name: '', guardian_mobile: ''
      });
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Registration failed'), 'error');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form className="stack-md" onSubmit={handleSubmit}>
      <div className="form-grid cols-3">
        <div className="form-group">
          <label>Student ID *</label>
          <input type="number" name="id" required placeholder="e.g. 26100123" value={formData.id} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Full Name *</label>
          <input type="text" name="name" required value={formData.name} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Academic Level *</label>
          <select name="level" required value={formData.level} onChange={handleChange}>
            <option value="UG">UG — Undergraduate</option>
            <option value="PG">PG — Postgraduate</option>
          </select>
        </div>
        <div className="form-group">
          <label>Arabic Name</label>
          <input type="text" name="arabic_name" dir="rtl" value={formData.arabic_name} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>College *</label>
          <select name="college" required value={selectedCollege} onChange={handleChange}>
            <option value="">Select College</option>
            {colleges.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </div>
        <div className="form-group">
          <label>Program</label>
          <input type="text" name="program" value={formData.program} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Custom / Fallback Price / Hr (EGP)</label>
          <input type="number" name="price_per_hr" min="0" step="100" placeholder="Optional — uses College Policy" value={formData.price_per_hr} onChange={handleChange} />
          <label className="checkbox-label" style={{ marginTop: '6px' }}>
            <input
              type="checkbox"
              checked={formData.use_custom_rate}
              onChange={(e) => setFormData(prev => ({ ...prev, use_custom_rate: e.target.checked }))}
            />
            Use Custom Override Rate (otherwise College + Level Policy applies)
          </label>
        </div>
        <div className="form-group">
          <label>University Email</label>
          <input type="email" name="email" value={formData.email} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Personal Email</label>
          <input type="email" name="personal_email" value={formData.personal_email} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Mobile</label>
          <input type="text" name="mobile" value={formData.mobile} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>National ID</label>
          <input type="text" name="national_id" value={formData.national_id} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Nationality</label>
          <input type="text" name="nationality" value={formData.nationality} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Birth Date</label>
          <input type="date" name="birth_date" value={formData.birth_date} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Admit Year *</label>
          <input type="number" name="admit_year" required value={formData.admit_year} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Guardian Name</label>
          <input type="text" name="guardian_name" value={formData.guardian_name} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Guardian Mobile</label>
          <input type="text" name="guardian_mobile" value={formData.guardian_mobile} onChange={handleChange} />
        </div>
      </div>

      <div className="form-actions">
        <button type="submit" className="btn-primary" disabled={submitting}>
          {submitting ? <span className="spinner-small" /> : <UserPlus size={16} />} Register Student
        </button>
      </div>
    </form>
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
      const headers = ["ID", "Level", "Name", "Arabic Name", "College", "Program", "Price Per Hr", "Email", "Personal Email", "Mobile", "National ID", "Nationality", "Admit Year", "Birth Date", "Guardian Name", "Guardian Mobile"];
      const example = ["26100123", "UG", "Ahmed Ali", "أحمد علي", "ENG", "Computer Eng", "4600.0", "ahmed@nu.edu.eg", "ahmed.personal@gmail.com", "01000000000", "29901010000000", "Egyptian", new Date().getFullYear().toString(), "2005-01-01", "Ali Hassan", "01011111111"];
      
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
    <div className="stack-lg">
      <div className="reg-pill-group">
        {BULK_REG_TYPES.map(type => (
          <label key={type} className={`reg-pill ${bType === type ? 'active' : ''}`}>
            <input
              type="radio"
              name="bulkRegType"
              value={type}
              checked={bType === type}
              onChange={(e) => setBType(e.target.value)}
            />
            {type}
          </label>
        ))}
      </div>

      <div className="reg-template-box">
        <p>Download the template and fill it with data. Supports PG/UG level labels and PowerCampus Master Export columns.</p>
        <button type="button" className="btn-secondary" onClick={handleDownloadTemplate}>
          <FileSpreadsheet size={16} /> Download Template
        </button>
      </div>

      <form className="stack-md" onSubmit={handleUpload}>
        <label className={`dropzone ${file ? 'has-file' : ''}`}>
          <input
            type="file"
            accept=".xlsx, .xls"
            className="dropzone-input"
            onChange={e => setFile(e.target.files?.[0] || null)}
          />
          <Upload size={26} />
          <span className="dropzone-title">{file ? file.name : 'Select or drop Excel file'}</span>
          <span className="dropzone-sub">Supported format: .xlsx / .xls</span>
        </label>

        <div>
          <button type="submit" className="btn-primary" disabled={!file || uploading}>
            {uploading ? <span className="spinner-small" /> : <Upload size={16} />} Process Bulk Upload
          </button>
        </div>
      </form>

      {failedRows.length > 0 && (
        <div className="stack-md">
          <div className="row-between">
            <h4 className="text-danger row-gap" style={{ margin: 0 }}>
              <AlertTriangle size={17} /> {failedRows.length} rows failed to import
            </h4>
            <button
              type="button"
              className="btn-secondary btn-sm"
              onClick={() => downloadRowsAsExcel(failedRows, `Failed_${bType.replace(/ /g, '_')}.xlsx`)}
            >
              <Download size={14} /> Download Failed Rows (.xlsx)
            </button>
          </div>
          <div className="table-wrapper">
            <table className="data-table">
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
  );
}
