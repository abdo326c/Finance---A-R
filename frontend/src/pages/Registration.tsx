import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { UserPlus, Upload, FileSpreadsheet, Download, AlertTriangle, CheckCircle2, Info, ExternalLink } from 'lucide-react';
import './Registration.css';
import { api, BULK_TIMEOUT_MS } from '../utils/api';
import { useLookups, type ProgramOption } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { downloadRowsAsExcel } from '../utils/exportExcel';
import { getApiErrorMessage, getApiRejectedRows } from '../utils/apiError';
import { getActiveWorkspace } from '../utils/workspace';
import ProgramSelect from '../components/ProgramSelect';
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
        {activeTab === 'manual' && <ManualEntryTab colleges={colleges} collegeNames={lookups.college_names} programs={lookups.programs} defaultAdmitYear={lookups.active_tx_year} showFlash={showFlash} />}
        {activeTab === 'bulk' && <BulkUploadTab showFlash={showFlash} />}
      </div>
    </div>
  );
}

interface LookupResult {
  student_id: number;
  exists_in_ar: boolean;
  exists_in_master: boolean;
  student: {
    name: string;
    college: string;
    program: string;
    email: string;
    mobile: string;
    national_id: string;
  } | null;
}

function inferAdmitYearFromStudentId(rawId: string): string | null {
  const digits = rawId.replace(/\D/g, '').replace(/^0+/, '');
  if (digits.length < 5) return null;
  if (digits.length === 5) {
    if ('6789'.includes(digits[0])) return String(2000 + Number(digits[0]));
    return null;
  }
  if (digits.length >= 8) {
    const yyyy = Number(digits.slice(0, 4));
    if (yyyy >= 2006 && yyyy <= 2035) return String(yyyy);
  }
  const yy = Number(digits.slice(0, 2));
  if (yy >= 6 && yy <= 35) return String(2000 + yy);
  return null;
}

function ManualEntryTab({ colleges, collegeNames, programs, defaultAdmitYear, showFlash }: { colleges: string[], collegeNames: Record<string, string>, programs: ProgramOption[], defaultAdmitYear: number, showFlash: (m: string, t: 'success'|'error') => void }) {
  const navigate = useNavigate();
  const expectedLevel = getActiveWorkspace() === 'ug' ? 'UG' : 'PG';
  const [formData, setFormData] = useState({
    id: '',
    name: '',
    level: expectedLevel,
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
  const [checkingId, setCheckingId] = useState(false);
  const [lookupResult, setLookupResult] = useState<LookupResult | null>(null);
  const wasAutoFilledRef = useRef(false);
  const admitEditedRef = useRef(false);

  const selectedCollege = formData.college || colleges[0] || '';
  const trimmedId = formData.id.trim();
  const matchedLookup = lookupResult && String(lookupResult.student_id) === trimmedId ? lookupResult : null;
  const isDuplicateAr = Boolean(matchedLookup?.exists_in_ar);
  const isExistingMaster = Boolean(matchedLookup?.exists_in_master && !matchedLookup.exists_in_ar);
  const isAvailableNew = Boolean(matchedLookup && !matchedLookup.exists_in_ar && !matchedLookup.exists_in_master);

  useEffect(() => {
    const numericId = Number(trimmedId);
    if (!trimmedId || !Number.isInteger(numericId) || numericId <= 0) {
      return;
    }

    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setCheckingId(true);
      try {
        const res = await api.get<LookupResult>(`/api/registration/lookup/${numericId}`, {
          signal: controller.signal,
        });
        const data = res.data;
        setLookupResult(data);
        if (data.exists_in_master && !data.exists_in_ar && data.student) {
          wasAutoFilledRef.current = true;
          const st = data.student;
          setFormData(prev => ({
            ...prev,
            name: st.name || prev.name,
            college: st.college || prev.college,
            program: st.program || '',
            email: st.email || '',
            mobile: st.mobile || '',
            national_id: st.national_id || '',
          }));
        } else {
          wasAutoFilledRef.current = false;
        }
      } catch {
        if (!controller.signal.aborted) {
          setLookupResult(null);
        }
      } finally {
        if (!controller.signal.aborted) {
          setCheckingId(false);
        }
      }
    }, 350);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [trimmedId]);

  const handleChange = (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const { name, value } = e.target;
    if (name === 'admit_year') {
      admitEditedRef.current = true;
    }
    if (name === 'id') {
      setLookupResult(null);
      setCheckingId(false);
      const inferredAdmit = !admitEditedRef.current ? inferAdmitYearFromStudentId(value) : null;
      if (wasAutoFilledRef.current) {
        wasAutoFilledRef.current = false;
        setFormData(prev => ({
          ...prev,
          id: value,
          name: '',
          college: '',
          program: '',
          email: '',
          mobile: '',
          national_id: '',
          admit_year: inferredAdmit ?? prev.admit_year,
        }));
        return;
      }
      if (inferredAdmit) {
        setFormData(prev => ({ ...prev, id: value, admit_year: inferredAdmit }));
        return;
      }
    }
    setFormData(prev => ({ ...prev, [name]: value }));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isDuplicateAr) {
      showFlash(`Student ID ${trimmedId} already exists in Finance A/R. Duplicate student IDs are not allowed.`, 'error');
      return;
    }
    setSubmitting(true);

    try {
      const res = await api.post<{ message?: string }>('/api/registration/', {
        id: Number(formData.id),
        name: formData.name || null,
        level: formData.level || 'UG',
        arabic_name: formData.arabic_name || null,
        college: selectedCollege || null,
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

      showFlash(res.data?.message || `Student ${formData.name || trimmedId} registered successfully!`, 'success');
      wasAutoFilledRef.current = false;
      admitEditedRef.current = false;
      setLookupResult(null);
      setFormData({
        id: '', name: '', level: expectedLevel, arabic_name: '', college: '', program: '', price_per_hr: '', use_custom_rate: false,
        email: '', personal_email: '', mobile: '', national_id: '', nationality: 'Egyptian', birth_date: '',
        admit_year: String(defaultAdmitYear || new Date().getFullYear()), guardian_name: '', guardian_mobile: ''
      });
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Registration failed'), 'error');
    } finally {
      setSubmitting(false);
    }
  };

  const collegeOptions = isExistingMaster && formData.college && !colleges.includes(formData.college)
    ? [formData.college, ...colleges]
    : colleges;

  return (
    <form className="stack-md" onSubmit={handleSubmit}>
      {checkingId && trimmedId && (
        <div className="reg-lookup-banner reg-lookup-info">
          <span className="spinner-small" />
          <span>Checking Student ID {trimmedId}...</span>
        </div>
      )}

      {!checkingId && isDuplicateAr && (
        <div className="reg-lookup-banner reg-lookup-danger" role="alert">
          <div className="reg-lookup-text">
            <AlertTriangle size={16} />
            <span>
              <strong>Duplicate Blocked:</strong> Student ID <strong>{trimmedId}</strong>
              {matchedLookup?.student?.name ? ` (${matchedLookup.student.name})` : ''} already exists in Finance A/R — duplicate IDs are not allowed.
            </span>
          </div>
          <button
            type="button"
            className="btn-secondary btn-sm"
            onClick={() => navigate(`/explorer?sid=${encodeURIComponent(trimmedId)}`)}
          >
            <ExternalLink size={13} /> Open in Student Explorer
          </button>
        </div>
      )}

      {!checkingId && isExistingMaster && (
        <div className="reg-lookup-banner reg-lookup-info" role="status">
          <div className="reg-lookup-text">
            <Info size={16} />
            <span>
              <strong>Found in Student Payments Database:</strong> identity fields auto-filled (no duplicate will be created). Enter <strong>Price / Credit Hour</strong> and <strong>Admit Year</strong> to link their Finance A/R billing profile.
            </span>
          </div>
        </div>
      )}

      {!checkingId && isAvailableNew && (
        <div className="reg-lookup-banner reg-lookup-ok" role="status">
          <div className="reg-lookup-text">
            <CheckCircle2 size={16} />
            <span>Student ID <strong>{trimmedId}</strong> is available for registration.</span>
          </div>
        </div>
      )}

      <div className="form-grid cols-3">
        <div className="form-group">
          <label>Student ID *</label>
          <input type="number" name="id" required min="1" placeholder="e.g. 26100123" value={formData.id} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Full Name {isExistingMaster ? '(from Master)' : '*'}</label>
          <input
            type="text"
            name="name"
            required={!isExistingMaster}
            readOnly={isExistingMaster}
            className={isExistingMaster ? 'reg-readonly-input' : ''}
            value={formData.name}
            onChange={handleChange}
          />
        </div>
        <div className="form-group">
          <label>Academic Level * ({expectedLevel} Module)</label>
          <select name="level" required value={expectedLevel} disabled className="reg-readonly-input" title={`This workspace accepts ${expectedLevel} students only`}>
            <option value="UG">UG — Undergraduate</option>
            <option value="PG">PG — Postgraduate</option>
          </select>
        </div>
        <div className="form-group">
          <label>Arabic Name</label>
          <input type="text" name="arabic_name" dir="rtl" value={formData.arabic_name} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>College {isExistingMaster ? '(from Master)' : '*'}</label>
          <select
            name="college"
            required={!isExistingMaster}
            disabled={isExistingMaster}
            className={isExistingMaster ? 'reg-readonly-input' : ''}
            value={isExistingMaster ? formData.college : selectedCollege}
            onChange={handleChange}
          >
            <option value="">Select College</option>
            {collegeOptions.map(c => <option key={c} value={c}>{collegeNames[c] || c}</option>)}
          </select>
        </div>
        <div className="form-group">
          <label htmlFor="reg-program">Program</label>
          {isExistingMaster ? (
            <input id="reg-program" type="text" name="program" readOnly className="reg-readonly-input" value={formData.program} />
          ) : (
            <ProgramSelect
              id="reg-program"
              programs={programs.filter(p => p.level === expectedLevel)}
              value={formData.program}
              onChange={(program, option) => setFormData(prev => ({
                ...prev,
                program,
                college: option?.college && colleges.includes(option.college) ? option.college : prev.college,
              }))}
            />
          )}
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
          <input
            type="email"
            name="email"
            readOnly={isExistingMaster}
            className={isExistingMaster ? 'reg-readonly-input' : ''}
            value={formData.email}
            onChange={handleChange}
          />
        </div>
        <div className="form-group">
          <label>Personal Email</label>
          <input type="email" name="personal_email" value={formData.personal_email} onChange={handleChange} />
        </div>
        <div className="form-group">
          <label>Mobile</label>
          <input
            type="text"
            name="mobile"
            readOnly={isExistingMaster}
            className={isExistingMaster ? 'reg-readonly-input' : ''}
            value={formData.mobile}
            onChange={handleChange}
          />
        </div>
        <div className="form-group">
          <label>National ID / Passport</label>
          <input
            type="text"
            name="national_id"
            readOnly={isExistingMaster}
            className={isExistingMaster ? 'reg-readonly-input' : ''}
            value={formData.national_id}
            onChange={handleChange}
          />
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
        <button type="submit" className="btn-primary" disabled={submitting || checkingId || isDuplicateAr}>
          {submitting ? <span className="spinner-small" /> : <UserPlus size={16} />} {isExistingMaster ? 'Link Billing Profile' : 'Register Student'}
        </button>
      </div>
    </form>
  );
}

const BULK_REG_TYPES = [
  "New Students Registration",
  "Update Student Master Data",
  "Bulk Academic Status",
  "Bulk Financial Status",
  "Bulk Siblings",
  "Bulk Sponsors"
];

function BulkUploadTab({ showFlash }: { showFlash: (m: string, t: 'success'|'error') => void }) {
  const expectedLevel = getActiveWorkspace() === 'ug' ? 'UG' : 'PG';
  const [bType, setBType] = useState(BULK_REG_TYPES[0]);
  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [failedRows, setFailedRows] = useState<Array<Record<string, unknown>>>([]);

  const handleDownloadTemplate = async () => {
    if (bType === "New Students Registration") {
      downloadRowsAsExcel(
        [
          {
            ID: 26100123,
            Level: expectedLevel,
            Name: 'Ahmed Ali',
            'Arabic Name': 'أحمد علي',
            College: expectedLevel === 'UG' ? 'IT_CS' : 'BBA',
            Program: expectedLevel === 'UG' ? 'Computer Science' : 'Executive MBA',
            'Price Per Hr': 4600,
            Email: 'ahmed@nu.edu.eg',
            'Personal Email': 'ahmed.personal@gmail.com',
            Mobile: '01000000000',
            'National ID': '29901010000000',
            Nationality: 'Egyptian',
            'Admit Year': new Date().getFullYear(),
            'Birth Date': '2005-01-01',
            'Guardian Name': 'Ali Hassan',
            'Guardian Mobile': '01011111111',
          },
        ],
        'Template_Students.xlsx',
        'Students'
      );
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
          headers: { 'Content-Type': 'multipart/form-data' },
          timeout: BULK_TIMEOUT_MS,
        });
        showFlash(res.data.message, res.data.failed_count === 0 ? 'success' : 'error');
        if (res.data.failed_rows?.length > 0) setFailedRows(res.data.failed_rows);
      } else {
        formData.append('b_type', bType);
        const res = await api.post('/api/bulk/upload', formData, {
          headers: { 'Content-Type': 'multipart/form-data' },
          timeout: BULK_TIMEOUT_MS,
        });
        const success = res.data.success_count;
        const failed = res.data.failed_count;
        showFlash(`Batch complete: ${success} successful, ${failed} failed.`, failed === 0 ? 'success' : 'error');
        if (res.data.failed_rows?.length > 0) setFailedRows(res.data.failed_rows);
      }
      
      setFile(null);
    } catch (err: unknown) {
      showFlash(getApiErrorMessage(err, 'Upload failed'), 'error');
      const rejected = getApiRejectedRows(err);
      if (rejected.length > 0) setFailedRows(rejected);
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
        <p>
          {bType === "New Students Registration"
            ? 'Download the Excel template and fill it with data. Supports PG/UG level labels. Duplicate Student IDs (already in Finance A/R or repeated in the Excel file) are rejected automatically. For students already in Student Payments Database, Name and College are optional.'
            : bType === "Update Student Master Data"
            ? 'Include ID (or Student ID) plus only the columns you want to change (e.g. Level, Nationality, Mobile, Email, College, Program). Blank cells or omitted columns are left untouched, and no duplicate students are created.'
            : 'Download the template and fill it with data. Ensure codes match system lookups.'}
        </p>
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
                    <td>{String(r.ID ?? r['Student ID'] ?? r.student_id ?? '')}</td>
                    <td>{String(r.Name ?? r.name ?? '')}</td>
                    <td className="text-danger">{String(r["Error Reason"] ?? r.reason ?? '')}</td>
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
