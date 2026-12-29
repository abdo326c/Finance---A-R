import React, { useState, useEffect, useCallback } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowUpRight, Search, Download, FileText, Medal, Edit3, Save, User, Users, GraduationCap, Mail, HeartHandshake, AlertTriangle, Calculator, DollarSign, Unlock, Copy, Check, Paperclip } from 'lucide-react';
import './StudentExplorer.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { hasPaymentsAccess, isEditorOrAdmin } from '../utils/auth';
import { switchToFawryApp } from '../utils/sso';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';
import ProgramSelect from '../components/ProgramSelect';
import StudentAttachments from '../components/StudentAttachments';
import { currentTerm, currentTxYear } from '../utils/academicYear';

interface StudentSearchItem {
  id: number;
  name: string;
  level?: string | null;
  college?: string | null;
  email: string;
}

interface StudentMasterData {
  id: number;
  name: string;
  level?: string | null;
  arabic_name?: string | null;
  college: string;
  program: string | null;
  email: string | null;
  personal_email?: string | null;
  mobile: string | null;
  national_id: string | null;
  nationality: string | null;
  admit_year: number | null;
  birth_date?: string | null;
  guardian_name?: string | null;
  guardian_mobile?: string | null;
  price_per_hr: number | null;
  use_custom_rate?: boolean;
  effective_rate?: number | null;
  rate_currency?: string | null;
  rate_source?: string;
  active_academic_year?: string;
  is_sponsored: boolean;
  sponsor_name: string | null;
  sibling_id: number | string | null;
  general_notes: string | null;
  identity_source?: string;
}

interface StudentProfileResponse {
  student: StudentMasterData;
  status: string;
  financial_status: string;
  status_history: Array<{ term: string; year: number; status: string }>;
  financial_history: Array<{
    term: string;
    year: number;
    status: string;
    comment: string;
    created_at: string;
    created_by: string;
  }>;
  scholarships: Array<{
    term: string;
    year: number;
    name: string;
    percentage: number;
    is_active: boolean;
  }>;
}

function getLevelBadgeClass(level?: string | null): string {
  if (level === 'PG') return 'badge-warning';
  if (level === 'UG') return 'badge-info';
  return 'badge-neutral';
}

function getStatusBadgeClass(status: string): string {
  switch (status) {
    case 'Active':
      return 'badge-success';
    case 'Semester Withdraw':
      return 'badge-warning';
    case 'Inactive':
      return 'badge-danger';
    case 'Graduated':
      return 'badge-info';
    default:
      return 'badge-neutral';
  }
}

export default function StudentExplorer() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const initialSidParam = searchParams.get('sid');
  const initialTabParam = searchParams.get('tab');
  const { lookups } = useLookups();
  const { toast } = useToast();
  const canEdit = isEditorOrAdmin();

  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<StudentSearchItem[]>([]);
  const [isSearching, setIsSearching] = useState(false);
  const [profile, setProfile] = useState<StudentProfileResponse | null>(null);
  
  const [activeTab, setActiveTab] = useState(() => {
    const allowed = ['profile', 'history', 'fin_history', 'scholarships', 'attachments'];
    return initialTabParam && allowed.includes(initialTabParam) ? initialTabParam : 'profile';
  });
  const [attachmentCount, setAttachmentCount] = useState<number | null>(null);
  const [editMode, setEditMode] = useState(false);
  
  const [editData, setEditData] = useState<Partial<StudentMasterData>>({});
  const [newStatus, setNewStatus] = useState({ term: lookups.active_term || currentTerm(), year: lookups.active_tx_year || currentTxYear(), status: 'Active' });
  const [newFinStatus, setNewFinStatus] = useState({ term: lookups.active_term || currentTerm(), year: lookups.active_tx_year || currentTxYear(), status: 'Good Standing', comment: '' });

  const validColleges = lookups.colleges;
  const collegeName = (code: string | null | undefined) => (code ? lookups.college_names[code] || code : '');
  // The program decides the level; it can be chosen only when the program is not on the list.
  const editProgram = lookups.programs.find(p => p.name === editData.program);
  const editLevel = editProgram?.level || editData.level || '';
  const validTerms = lookups.terms;
  const validStatuses = lookups.statuses;

  const executeSearch = async (query: string) => {
    try {
      setIsSearching(true);
      const res = await api.get<StudentSearchItem[]>(`/api/lookups/students/search?q=${encodeURIComponent(query)}`);
      setSearchResults(res.data);
    } catch (e) {
      console.error(e);
    } finally {
      setIsSearching(false);
    }
  };

  useEffect(() => {
    const delayDebounceFn = setTimeout(() => {
      if (searchQuery.length >= 2) {
        executeSearch(searchQuery);
      } else {
        setSearchResults([]);
      }
    }, 400);
    return () => clearTimeout(delayDebounceFn);
  }, [searchQuery]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (searchQuery.length >= 2) {
      executeSearch(searchQuery);
    }
  };

  const loadProfile = useCallback(async (id: number) => {
    try {
      setAttachmentCount(null);
      const res = await api.get<StudentProfileResponse>(`/api/explorer/profile/${id}`);
      setProfile(res.data);
      if (res.data.status_history && res.data.status_history.length > 0) {
        setNewStatus(prev => ({...prev, term: res.data.status_history[0].term, year: res.data.status_history[0].year}));
      }
      if (res.data.financial_history && res.data.financial_history.length > 0) {
        setNewFinStatus(prev => ({...prev, term: res.data.financial_history[0].term, year: res.data.financial_history[0].year}));
      }
      setEditData(res.data.student);
      setSearchResults([]);
      setSearchQuery('');
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to load profile"));
    }
  }, [toast]);

  useEffect(() => {
    if (!initialSidParam || !/^\d+$/.test(initialSidParam.trim())) return;
    const timer = window.setTimeout(() => {
      void loadProfile(Number(initialSidParam.trim()));
    }, 0);
    return () => window.clearTimeout(timer);
  }, [initialSidParam, loadProfile]);

  const handleSaveMasterData = async () => {
    if (!profile) return;
    try {
      const payload = {
        name: editData.name || '',
        level: editLevel,
        arabic_name: editData.arabic_name || '',
        college: editData.college || '',
        program: editData.program || '',
        national_id: editData.national_id || '',
        email: editData.email || '',
        personal_email: editData.personal_email || '',
        mobile: editData.mobile || '',
        guardian_name: editData.guardian_name || '',
        guardian_mobile: editData.guardian_mobile || '',
        nationality: editData.nationality || '',
        admit_year: editData.admit_year ? Number(editData.admit_year) : null,
        price_per_hr: Number(editData.price_per_hr) || 0,
        use_custom_rate: Boolean(editData.use_custom_rate),
        is_sponsored: Boolean(editData.is_sponsored),
        sponsor_name: editData.sponsor_name || '',
        sibling_id: editData.sibling_id ? String(editData.sibling_id) : '',
        general_notes: editData.general_notes || '',
        // What the form opened with: the server saves only the identity fields
        // changed from these, so an edit made meanwhile in Student Payments survives.
        original: {
          name: profile.student.name ?? null,
          arabic_name: profile.student.arabic_name ?? null,
          college: profile.student.college ?? null,
          program: profile.student.program ?? null,
          national_id: profile.student.national_id ?? null,
          email: profile.student.email ?? null,
          personal_email: profile.student.personal_email ?? null,
          mobile: profile.student.mobile ?? null,
          guardian_name: profile.student.guardian_name ?? null,
          guardian_mobile: profile.student.guardian_mobile ?? null,
        },
      };
      await api.put(`/api/explorer/profile/${profile.student.id}`, payload);
      toast.success("Master data updated successfully");
      setEditMode(false);
      void loadProfile(profile.student.id);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to save data"));
    }
  };

  const handleUpdateStatus = async () => {
    if (!profile) return;
    try {
      await api.post(`/api/explorer/status/${profile.student.id}`, newStatus);
      toast.success("Status updated");
      void loadProfile(profile.student.id);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to update status"));
    }
  };

  const getInitials = (name: string) => {
    return name ? name.split(' ').slice(0,2).map(n => n[0]).join('').toUpperCase() : 'NU';
  };

  const [copiedSid, setCopiedSid] = useState(false);

  const handleCopyId = (id: number) => {
    navigator.clipboard.writeText(String(id));
    setCopiedSid(true);
    setTimeout(() => setCopiedSid(false), 1800);
  };

  return (
    <div className="page-container">
      <PageHeader
        title="Student Data Explorer"
        subtitle="Comprehensive CRM view for individual student profiles, financials, and master data."
        actions={
          <button
            type="button"
            className="btn-secondary"
            onClick={async () => {
              try {
                const res = await api.get('/api/explorer/export', { responseType: 'blob' });
                const url = window.URL.createObjectURL(new Blob([res.data]));
                const a = document.createElement('a');
                a.href = url;
                a.download = 'All_Students_Master_Data.xlsx';
                a.click();
              } catch (e: unknown) {
                toast.error(getApiErrorMessage(e, 'Failed to export students.'));
              }
            }}
          >
            <Download size={16} /> Export All Students
          </button>
        }
      />

      <div className="card exp-search-card">
        <form onSubmit={handleSearchSubmit} className="filter-bar">
          <div className="form-group">
            <label htmlFor="exp-search-input">Search Student ID, Name, or Email</label>
            <input
              id="exp-search-input"
              type="text"
              placeholder="e.g. 211001234, 'Ahmed', or email@nu.edu.eg"
              value={searchQuery}
              onChange={e => setSearchQuery(e.target.value)}
            />
          </div>
          <button type="submit" className="btn-primary" disabled={isSearching}>
            {isSearching ? <span className="spinner-small" /> : <><Search size={15} /> Search</>}
          </button>
        </form>

        {searchResults.length > 0 && (
          <div className="exp-dropdown">
            {searchResults.map(s => (
              <button
                key={s.id}
                type="button"
                className="exp-dropdown-item"
                onClick={() => loadProfile(s.id)}
              >
                <strong style={{ display: 'inline-flex', alignItems: 'center', gap: '8px' }}>
                  <span>{s.id} — {s.name}</span>
                  {s.level && <span className={`badge ${getLevelBadgeClass(s.level)}`}>{s.level}</span>}
                </strong>
                <span className="text-muted">{s.email}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {profile && (
        <div className="stack-lg animate-fade-in">
          <div className="exp-dossier">
            <div className="exp-dossier-banner">
              <div className="exp-avatar-wrap">
                <div className="exp-avatar-monogram">{getInitials(profile.student.name)}</div>
                <div className="exp-identity">
                  <div className="exp-identity-top">
                    <h2>{profile.student.name}</h2>
                    {profile.student.level && (
                      <span className={`badge ${getLevelBadgeClass(profile.student.level)}`}>
                        {profile.student.level}
                      </span>
                    )}
                    {profile.student.identity_source === 'fawry_master' && (
                      <span className="badge badge-info">Fawry Master</span>
                    )}
                    <span className={`badge ${getStatusBadgeClass(profile.status)}`}>{profile.status}</span>
                    {profile.financial_status === 'Financial Hold' && (
                      <span className="badge badge-danger">
                        <AlertTriangle size={11} /> FINANCIAL HOLD
                      </span>
                    )}
                  </div>
                  <div className="exp-identity-meta">
                    <button
                      type="button"
                      className={`exp-sid-pill ${copiedSid ? 'copied' : ''}`}
                      onClick={() => handleCopyId(profile.student.id)}
                      title="Click to copy Student ID"
                    >
                      <span>ID {profile.student.id}</span>
                      {copiedSid ? <Check size={12} /> : <Copy size={12} />}
                    </button>
                    {profile.student.arabic_name && (
                      <span dir="rtl">{profile.student.arabic_name}</span>
                    )}
                    <span>Admit Year: {profile.student.admit_year || '—'}</span>
                  </div>
                </div>
              </div>

              <div className="exp-kpi-strip">
                <div className="exp-kpi-box">
                  <span className="exp-kpi-box-label"><GraduationCap size={12} /> College</span>
                  <div className="exp-kpi-box-value">{collegeName(profile.student.college) || '—'}</div>
                </div>
                <div className="exp-kpi-box">
                  <span className="exp-kpi-box-label"><FileText size={12} /> Program</span>
                  <div className="exp-kpi-box-value">{profile.student.program || '—'}</div>
                </div>
                <div className="exp-kpi-box">
                  <span className="exp-kpi-box-label"><DollarSign size={12} /> Active Rate / Hr</span>
                  <div className="exp-kpi-box-value numeric" style={{ display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
                    <span>
                      {(profile.student.effective_rate ?? profile.student.price_per_hr)
                        ? `${(profile.student.effective_rate ?? profile.student.price_per_hr)!.toLocaleString()} ${profile.student.rate_currency || 'EGP'}`
                        : '—'}
                    </span>
                    <span className={`badge ${profile.student.rate_source === 'missing' ? 'badge-danger' : 'badge-info'}`} style={{ fontSize: '0.68rem' }}>
                      {profile.student.rate_source === 'policy' || profile.student.rate_source === 'policy_default_ug'
                        ? `Policy ${profile.student.active_academic_year || ''}`
                        : profile.student.rate_source === 'student_override'
                        ? 'Custom Override'
                        : profile.student.rate_source === 'student_fallback'
                        ? 'Student Fallback'
                        : 'Missing Rate'}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <div className="exp-dossier-footer">
              <div className="row-gap">
                <button type="button" className="btn-secondary btn-sm" onClick={() => navigate(`/statement?sid=${profile.student.id}`)}>
                  <FileText size={14} /> Statement of Account
                </button>
                <button type="button" className="btn-secondary btn-sm" onClick={() => navigate(`/scholarships?sid=${profile.student.id}`)}>
                  <Medal size={14} /> Scholarships
                </button>
                {canEdit && (
                  <button type="button" className="btn-secondary btn-sm" onClick={() => navigate(`/operations?sid=${profile.student.id}`)}>
                    <Calculator size={14} /> Post Transaction
                  </button>
                )}
                {hasPaymentsAccess() && (
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={async () => {
                      try {
                        await switchToFawryApp(profile.student.id);
                      } catch (err: unknown) {
                        toast.error(getApiErrorMessage(err, 'Unable to open student in Student Payments Database.'));
                      }
                    }}
                  >
                    <ArrowUpRight size={14} /> View Fawry Payments
                  </button>
                )}
              </div>
              <button
                type="button"
                className="btn-teal-soft btn-sm"
                onClick={() => {
                  const safeCsvCell = (v: unknown) => {
                    const s = String(v ?? '').replace(/"/g, '""');
                    const neutralized = /^[=+\-@\t\r]/.test(s) ? `'${s}` : s;
                    return `"${neutralized}"`;
                  };
                  const csv = [
                    'Student ID,Level,Name,Arabic Name,College,Program,Email,Personal Email,Mobile,Guardian Name,Guardian Mobile',
                    [
                      profile.student.id,
                      safeCsvCell(profile.student.level),
                      safeCsvCell(profile.student.name),
                      safeCsvCell(profile.student.arabic_name),
                      safeCsvCell(profile.student.college),
                      safeCsvCell(profile.student.program),
                      safeCsvCell(profile.student.email),
                      safeCsvCell(profile.student.personal_email),
                      safeCsvCell(profile.student.mobile),
                      safeCsvCell(profile.student.guardian_name),
                      safeCsvCell(profile.student.guardian_mobile),
                    ].join(','),
                  ].join('\n');
                  const url = window.URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8;' }));
                  const a = document.createElement('a'); a.href = url; a.download = `Student_${profile.student.id}_Profile.csv`; a.click();
                  window.URL.revokeObjectURL(url);
                }}
              >
                <Download size={14} /> Export Profile CSV
              </button>
            </div>
          </div>

          {profile.financial_status === 'Financial Hold' && (
            <div className="alert alert-warning" style={{ marginBottom: 0 }}>
              <div className="alert-body">
                <AlertTriangle size={18} />
                <div>
                  <strong>Financial Hold Active</strong>
                  <div>This student is strictly prohibited from registering for new semesters.</div>
                </div>
              </div>
            </div>
          )}

          <div className="tabs" style={{ marginBottom: 0, alignSelf: 'flex-start' }}>
            <button type="button" className={`tab-btn ${activeTab === 'profile' ? 'active' : ''}`} onClick={() => setActiveTab('profile')}><User size={15} /> Profile Details</button>
            <button type="button" className={`tab-btn ${activeTab === 'history' ? 'active' : ''}`} onClick={() => setActiveTab('history')}><FileText size={15} /> Academic History</button>
            <button type="button" className={`tab-btn ${activeTab === 'fin_history' ? 'active' : ''}`} onClick={() => setActiveTab('fin_history')}><AlertTriangle size={15} /> Financial Status</button>
            <button type="button" className={`tab-btn ${activeTab === 'scholarships' ? 'active' : ''}`} onClick={() => setActiveTab('scholarships')}><Medal size={15} /> Scholarships</button>
            <button type="button" className={`tab-btn ${activeTab === 'attachments' ? 'active' : ''}`} onClick={() => setActiveTab('attachments')}>
              <Paperclip size={15} /> Attachments{attachmentCount !== null ? ` (${attachmentCount})` : ''}
            </button>
          </div>

          {activeTab === 'profile' && (
            <div className="stack-md animate-fade-in">
              <div className="exp-dossier">
                <div className="exp-dossier-grid" style={{ borderTop: 'none' }}>
                  <div className="exp-dossier-tile">
                    <h3 className="exp-tile-title"><Mail size={13} /> Contact Details</h3>
                    <div className="exp-detail-row"><strong>University Email</strong> <span>{profile.student.email || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Personal Email</strong> <span>{profile.student.personal_email || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Mobile</strong> <span className="numeric">{profile.student.mobile || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Guardian</strong> <span>{profile.student.guardian_name || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Guardian Mobile</strong> <span className="numeric">{profile.student.guardian_mobile || '—'}</span></div>
                  </div>

                  <div className="exp-dossier-tile">
                    <h3 className="exp-tile-title"><User size={13} /> Identification</h3>
                    <div className="exp-detail-row">
                      <strong>Academic Level</strong>
                      <span>
                        {profile.student.level === 'PG'
                          ? 'PG — Postgraduate'
                          : profile.student.level === 'UG'
                          ? 'UG — Undergraduate'
                          : '—'}
                      </span>
                    </div>
                    {profile.student.arabic_name && (
                      <div className="exp-detail-row"><strong>Arabic Name</strong> <span dir="rtl">{profile.student.arabic_name}</span></div>
                    )}
                    <div className="exp-detail-row"><strong>National ID</strong> <span className="numeric">{profile.student.national_id || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Nationality</strong> <span>{profile.student.nationality || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Birth Date</strong> <span className="numeric">{profile.student.birth_date || '—'}</span></div>
                    <div className="exp-detail-row"><strong>Admit Year</strong> <span className="numeric">{profile.student.admit_year || '—'}</span></div>
                  </div>

                  <div className="exp-dossier-tile">
                    <h3 className="exp-tile-title"><HeartHandshake size={13} /> Sponsorship</h3>
                    {profile.student.is_sponsored ? (
                      <div className="exp-detail-row"><strong>Sponsor</strong> <span>{profile.student.sponsor_name || 'Sponsored Student'}</span></div>
                    ) : (
                      <div className="text-muted" style={{ fontSize: '0.82rem' }}>Self-funded (No Sponsor)</div>
                    )}
                  </div>

                  <div className="exp-dossier-tile">
                    <h3 className="exp-tile-title"><Users size={13} /> Sibling</h3>
                    {profile.student.sibling_id ? (
                      <div className="stack-md" style={{ gap: '8px' }}>
                        <div className="exp-detail-row"><strong>Sibling ID</strong> <span className="numeric">{profile.student.sibling_id}</span></div>
                        <button type="button" className="btn-secondary btn-sm" onClick={() => profile.student.sibling_id && loadProfile(Number(profile.student.sibling_id))}>Jump to Sibling</button>
                      </div>
                    ) : (
                      <div className="text-muted" style={{ fontSize: '0.82rem' }}>No linked sibling</div>
                    )}
                  </div>
                </div>
              </div>

              {profile.student.general_notes && (
                <div className="alert alert-warning" style={{ marginBottom: 0 }}>
                  <div className="alert-body">
                    <FileText size={16} />
                    <div>
                      <strong>General Notes</strong>
                      <div>{profile.student.general_notes}</div>
                    </div>
                  </div>
                </div>
              )}

              {canEdit && (
                <div>
                  <button type="button" className={editMode ? 'btn-primary' : 'btn-secondary'} onClick={() => setEditMode(!editMode)}>
                    {editMode ? 'Cancel Editing' : <><Unlock size={15} /> Unlock Edit Mode</>}
                  </button>

                  {editMode && (
                    <div className="exp-edit-panel stack-md animate-fade-in">
                      <h3 className="card-title"><Edit3 size={17} /> Edit Master Data</h3>

                      {/* Same fields, names and order as Edit Student in Student Payments. */}
                      <div className="form-grid cols-2">
                        <div className="form-group">
                          <label htmlFor="edit-id">Student ID</label>
                          <input id="edit-id" type="text" value={profile.student.id} disabled />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-national_id">National ID / Passport</label>
                          <input id="edit-national_id" type="text" value={editData.national_id || ''} onChange={e => setEditData({...editData, national_id: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-name">Full Name</label>
                          <input id="edit-name" type="text" value={editData.name || ''} onChange={e => setEditData({...editData, name: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-arabic_name">Arabic Name</label>
                          <input id="edit-arabic_name" type="text" dir="rtl" value={editData.arabic_name || ''} onChange={e => setEditData({...editData, arabic_name: e.target.value})} />
                        </div>
                        <div className="form-group" style={{ gridColumn: '1 / -1' }}>
                          <label htmlFor="edit-program">Program</label>
                          <ProgramSelect
                            id="edit-program"
                            programs={lookups.programs}
                            value={editData.program || ''}
                            onChange={(program, option) => setEditData({
                              ...editData,
                              program,
                              level: option?.level || editData.level,
                              college: editData.college || option?.college || '',
                            })}
                          />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-level">Academic Level</label>
                          <select id="edit-level" value={editLevel} disabled={Boolean(editProgram)} onChange={e => setEditData({...editData, level: e.target.value})}>
                            <option value="">-- Unset --</option>
                            <option value="UG">UG — Undergraduate</option>
                            <option value="PG">PG — Postgraduate</option>
                          </select>
                          <small className="text-muted">Filled from the program</small>
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-college">College</label>
                          <select id="edit-college" value={editData.college || ''} onChange={e => setEditData({...editData, college: e.target.value})}>
                            <option value="">-- Not recorded --</option>
                            {validColleges.map(c => <option key={c} value={c}>{collegeName(c)}</option>)}
                            {editData.college && !validColleges.includes(editData.college) && (
                              <option value={editData.college}>{collegeName(editData.college)}</option>
                            )}
                          </select>
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-email">University Email</label>
                          <input id="edit-email" type="email" value={editData.email || ''} onChange={e => setEditData({...editData, email: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-personal_email">Personal Email</label>
                          <input id="edit-personal_email" type="email" value={editData.personal_email || ''} onChange={e => setEditData({...editData, personal_email: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-mobile">Mobile</label>
                          <input id="edit-mobile" type="text" value={editData.mobile || ''} onChange={e => setEditData({...editData, mobile: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-guardian_name">Guardian Name</label>
                          <input id="edit-guardian_name" type="text" value={editData.guardian_name || ''} onChange={e => setEditData({...editData, guardian_name: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label htmlFor="edit-guardian_mobile">Guardian Mobile</label>
                          <input id="edit-guardian_mobile" type="text" value={editData.guardian_mobile || ''} onChange={e => setEditData({...editData, guardian_mobile: e.target.value})} />
                        </div>
                      </div>

                      <h4 className="card-title">Finance A/R only</h4>
                      <div className="form-grid cols-3">
                        <div className="form-group">
                          <label>Nationality</label>
                          <select
                            value={editData.nationality || ''}
                            onChange={e => setEditData({...editData, nationality: e.target.value})}
                          >
                            <option value="">-- Unset (Defaults to Egyptian / EGP) --</option>
                            <option value="Egyptian">Egyptian (EGP)</option>
                            <option value="Non-Egyptian">Non-Egyptian (USD)</option>
                            {editData.nationality && editData.nationality !== 'Egyptian' && editData.nationality !== 'Non-Egyptian' && (
                              <option value={editData.nationality}>{editData.nationality} (USD)</option>
                            )}
                          </select>
                        </div>
                        <div className="form-group">
                          <label>Admit Year</label>
                          <input
                            type="number"
                            value={editData.admit_year ?? ''}
                            onChange={e => setEditData({...editData, admit_year: e.target.value ? parseInt(e.target.value, 10) : null})}
                          />
                        </div>
                        <div className="form-group">
                          <label>Custom / Fallback Price/Hr (EGP)</label>
                          <input type="number" value={editData.price_per_hr || ''} onChange={e => setEditData({...editData, price_per_hr: parseFloat(e.target.value)})} />
                        </div>
                        <div className="form-group" style={{ justifyContent: 'flex-end' }}>
                          <label className="checkbox-label">
                            <input type="checkbox" checked={Boolean(editData.use_custom_rate)} onChange={e => setEditData({...editData, use_custom_rate: e.target.checked})} />
                            Use Custom Override Rate
                          </label>
                        </div>
                        <div className="form-group" style={{ justifyContent: 'flex-end' }}>
                          <label className="checkbox-label">
                            <input type="checkbox" id="is_sponsored" checked={editData.is_sponsored || false} onChange={e => setEditData({...editData, is_sponsored: e.target.checked})} />
                            Is Sponsored?
                          </label>
                        </div>
                        <div className="form-group">
                          <label>Sponsor Name</label>
                          <input type="text" disabled={!editData.is_sponsored} value={editData.sponsor_name || ''} onChange={e => setEditData({...editData, sponsor_name: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label>Sibling ID</label>
                          <input type="text" value={editData.sibling_id || ''} onChange={e => setEditData({...editData, sibling_id: e.target.value})} />
                        </div>
                      </div>

                      <div className="form-group">
                        <label>General Notes (Internal use)</label>
                        <textarea value={editData.general_notes || ''} onChange={e => setEditData({...editData, general_notes: e.target.value})} rows={3} />
                      </div>

                      <div className="form-actions" style={{ marginTop: 0 }}>
                        <button type="button" className="btn-primary" onClick={handleSaveMasterData}>
                          <Save size={16} /> Save Master Data Changes
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {activeTab === 'history' && (
            <div className="ledger-sheet animate-fade-in">
              <div className="ledger-telemetry">
                <div className="telemetry-metrics">
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Ledger View</span>
                    <span className="telemetry-value">Academic Status History</span>
                  </div>
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Entries</span>
                    <span className="telemetry-value numeric">{profile.status_history.length}</span>
                  </div>
                </div>
              </div>
              {profile.status_history.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Status</th></tr></thead>
                    <tbody>
                      {profile.status_history.map((s, idx) => (
                        <tr key={idx}>
                          <td>{s.term}</td>
                          <td className="numeric">{s.year}</td>
                          <td><span className={`badge ${getStatusBadgeClass(s.status)}`}>{s.status}</span></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted" style={{ padding: '20px' }}>No status history yet.</p>
              )}

              {canEdit && (
                <div className="exp-inline-form stack-md">
                  <h4 className="card-title">Update / Add Status</h4>
                  <div className="filter-bar">
                    <div className="form-group">
                      <label>Term</label>
                      <select value={newStatus.term} onChange={e => setNewStatus({...newStatus, term: e.target.value})}>
                        {validTerms.map(t => <option key={t} value={t}>{t}</option>)}
                      </select>
                    </div>
                    <div className="form-group">
                      <label>Year</label>
                      <input type="number" value={newStatus.year} onChange={e => setNewStatus({...newStatus, year: parseInt(e.target.value)})} />
                    </div>
                    <div className="form-group">
                      <label>Status</label>
                      <select value={newStatus.status} onChange={e => setNewStatus({...newStatus, status: e.target.value})}>
                        {validStatuses.map(s => <option key={s} value={s}>{s}</option>)}
                      </select>
                    </div>
                    <button type="button" className="btn-primary" onClick={handleUpdateStatus}>Update</button>
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === 'fin_history' && (
            <div className="ledger-sheet animate-fade-in">
              <div className="ledger-telemetry">
                <div className="telemetry-metrics">
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Ledger View</span>
                    <span className="telemetry-value">Financial Status History</span>
                  </div>
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Records</span>
                    <span className="telemetry-value numeric">{profile.financial_history?.length ?? 0}</span>
                  </div>
                </div>
              </div>
              {profile.financial_history && profile.financial_history.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Status</th><th>Comment</th><th>Date</th><th>User</th></tr></thead>
                    <tbody>
                      {profile.financial_history.map((h, idx) => (
                        <tr key={idx}>
                          <td>{h.term}</td>
                          <td className="numeric">{h.year}</td>
                          <td>
                            <span className={`badge ${h.status === 'Good Standing' || h.status === 'Cleared' ? 'badge-success' : h.status === 'Financial Hold' ? 'badge-danger' : 'badge-info'}`}>
                              {h.status}
                            </span>
                          </td>
                          <td>{h.comment}</td>
                          <td className="numeric">{new Date(h.created_at).toLocaleString()}</td>
                          <td>{h.created_by}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted" style={{ padding: '20px' }}>No financial status history found. Student is implicitly in Good Standing.</p>
              )}

              {canEdit && (
                <div className="exp-inline-form stack-md">
                  <h4 className="card-title">Update Financial Status</h4>
                  <div className="filter-bar">
                    <div className="form-group">
                      <label>Term</label>
                      <select value={newFinStatus.term} onChange={e => setNewFinStatus({...newFinStatus, term: e.target.value})}>
                        {validTerms.map(t => <option key={t} value={t}>{t}</option>)}
                      </select>
                    </div>
                    <div className="form-group" style={{ maxWidth: '110px' }}>
                      <label>Year</label>
                      <input type="number" value={newFinStatus.year} onChange={e => setNewFinStatus({...newFinStatus, year: parseInt(e.target.value)})} />
                    </div>
                    <div className="form-group">
                      <label>Status</label>
                      <select value={newFinStatus.status} onChange={e => setNewFinStatus({...newFinStatus, status: e.target.value})}>
                        <option value="Good Standing">Good Standing</option>
                        <option value="Financial Hold">Financial Hold</option>
                        <option value="Cleared">Cleared</option>
                      </select>
                    </div>
                    <div className="form-group" style={{ flex: '2 1 240px' }}>
                      <label>Comment (Required)</label>
                      <input type="text" placeholder="Reason for hold or clearance..." value={newFinStatus.comment} onChange={e => setNewFinStatus({...newFinStatus, comment: e.target.value})} />
                    </div>
                    <button
                      type="button"
                      className="btn-primary"
                      onClick={async () => {
                        if (!newFinStatus.comment.trim()) {
                          toast.warning("Comment is required to update financial status.");
                          return;
                        }
                        try {
                          await api.post(`/api/explorer/financial_status/${profile.student.id}`, newFinStatus);
                          toast.success("Financial status updated");
                          void loadProfile(profile.student.id);
                          setNewFinStatus({...newFinStatus, comment: ''});
                        } catch (e: unknown) { toast.error(getApiErrorMessage(e, "Failed to update financial status")); }
                      }}
                    >
                      Update
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === 'scholarships' && (
            <div className="ledger-sheet animate-fade-in">
              <div className="ledger-telemetry">
                <div className="telemetry-metrics">
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Ledger View</span>
                    <span className="telemetry-value">Scholarships (All Terms)</span>
                  </div>
                  <div className="telemetry-metric">
                    <span className="telemetry-label">Awards</span>
                    <span className="telemetry-value numeric">{profile.scholarships.length}</span>
                  </div>
                </div>
              </div>
              {profile.scholarships.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Scholarship</th><th className="num-col">Percentage</th><th>Status</th></tr></thead>
                    <tbody>
                      {profile.scholarships.map((s, idx) => (
                        <tr key={idx}>
                          <td>{s.term}</td>
                          <td className="numeric">{s.year}</td>
                          <td>{s.name}</td>
                          <td className="num-col numeric">{s.percentage.toFixed(1)}%</td>
                          <td><span className={`badge ${s.is_active ? 'badge-active' : 'badge-inactive'}`}>{s.is_active ? 'Active' : 'Inactive'}</span></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted" style={{ padding: '20px' }}>No scholarships found for this student.</p>
              )}
            </div>
          )}

          {activeTab === 'attachments' && (
            <StudentAttachments
              studentId={profile.student.id}
              canEdit={canEdit}
              onCountChange={setAttachmentCount}
            />
          )}
        </div>
      )}
    </div>
  );
}
