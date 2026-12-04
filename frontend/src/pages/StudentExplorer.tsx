import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { Search, Download, FileText, Medal, Edit3, Save, User, Users, GraduationCap, Mail, HeartHandshake, AlertTriangle, Calculator, DollarSign, Unlock } from 'lucide-react';
import './StudentExplorer.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

interface StudentSearchItem {
  id: number;
  name: string;
  email: string;
}

interface StudentMasterData {
  id: number;
  name: string;
  college: string;
  program: string | null;
  email: string | null;
  mobile: string | null;
  national_id: string | null;
  nationality: string | null;
  admit_year: number | null;
  birth_date?: string | null;
  price_per_hr: number | null;
  is_sponsored: boolean;
  sponsor_name: string | null;
  sibling_id: number | string | null;
  general_notes: string | null;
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

const STATUS_COLORS: Record<string, string> = {
  "Active": "background-color: #d4edda; color: #155724; border: 1px solid #c3e6cb;",
  "Semester Withdraw": "background-color: #fff3cd; color: #856404; border: 1px solid #ffeeba;",
  "Inactive": "background-color: #f8d7da; color: #721c24; border: 1px solid #f5c6cb;",
  "Graduated": "background-color: #d1ecf1; color: #0c5460; border: 1px solid #bee5eb;",
  "Program Withdraw": "background-color: #e2e3e5; color: #383d41; border: 1px solid #d6d8db;",
  "Test": "background-color: #f8f9fa; color: #6c757d; border: 1px dashed #6c757d;"
};

export default function StudentExplorer() {
  const navigate = useNavigate();
  const { lookups } = useLookups();
  const { toast } = useToast();
  const canEdit = isEditorOrAdmin();

  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<StudentSearchItem[]>([]);
  const [isSearching, setIsSearching] = useState(false);
  const [profile, setProfile] = useState<StudentProfileResponse | null>(null);
  
  const [activeTab, setActiveTab] = useState('profile');
  const [editMode, setEditMode] = useState(false);
  
  const [editData, setEditData] = useState<Partial<StudentMasterData>>({});
  const [newStatus, setNewStatus] = useState({ term: 'Spring', year: 2026, status: 'Active' });
  const [newFinStatus, setNewFinStatus] = useState({ term: 'Spring', year: 2026, status: 'Good Standing', comment: '' });

  const validColleges = lookups.colleges;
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

  const loadProfile = async (id: number) => {
    try {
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
  };

  const handleSaveMasterData = async () => {
    if (!profile) return;
    try {
      const payload = {
        name: editData.name || '',
        college: editData.college || '',
        program: editData.program || '',
        email: editData.email || '',
        mobile: editData.mobile || '',
        price_per_hr: Number(editData.price_per_hr) || 0,
        is_sponsored: Boolean(editData.is_sponsored),
        sponsor_name: editData.sponsor_name || '',
        sibling_id: editData.sibling_id ? String(editData.sibling_id) : '',
        general_notes: editData.general_notes || '',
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
                <strong>{s.id} — {s.name}</strong>
                <span className="text-muted">{s.email}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {profile && (
        <div className="stack-lg animate-fade-in">
          <div className="exp-profile-banner">
            <div className="exp-avatar-wrap">
              <div className="exp-avatar">{getInitials(profile.student.name)}</div>
              <div className="exp-identity">
                <div className="row-gap">
                  <h2>{profile.student.name}</h2>
                  {profile.financial_status === 'Financial Hold' && (
                    <span className="badge badge-danger">
                      <AlertTriangle size={12} /> FINANCIAL HOLD
                    </span>
                  )}
                </div>
                <p>Student ID: <b>{profile.student.id}</b> &middot; Admit Year: {profile.student.admit_year || '—'}</p>
              </div>
            </div>

            <span
              className="badge"
              style={{
                padding: '6px 14px',
                fontSize: '0.78rem',
                ...(STATUS_COLORS[profile.status]
                  ? Object.fromEntries(STATUS_COLORS[profile.status].split(';').filter(Boolean).map(s => s.split(':').map(v => v.trim())))
                  : { backgroundColor: '#e2e3e5', color: '#383d41' })
              }}
            >
              {profile.status}
            </span>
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

          <div className="row-gap">
            <button type="button" className="btn-secondary" onClick={() => navigate(`/statement?sid=${profile.student.id}`)}>
              <FileText size={15} /> Statement of Account
            </button>
            <button type="button" className="btn-secondary" onClick={() => navigate(`/scholarships?sid=${profile.student.id}`)}>
              <Medal size={15} /> Scholarships
            </button>
            {canEdit && (
              <button type="button" className="btn-secondary" onClick={() => navigate(`/operations?sid=${profile.student.id}`)}>
                <Calculator size={15} /> Post Transaction
              </button>
            )}
            <button
              type="button"
              className="btn-secondary"
              onClick={() => {
                const csv = `Student ID,Name,College,Program,Email,Mobile\n${profile.student.id},"${profile.student.name}","${profile.student.college}","${profile.student.program}","${profile.student.email}","${profile.student.mobile}"`;
                const url = window.URL.createObjectURL(new Blob([csv]));
                const a = document.createElement('a'); a.href = url; a.download = `Student_${profile.student.id}_Profile.csv`; a.click();
              }}
            >
              <Download size={15} /> Export Profile CSV
            </button>
          </div>

          <div className="tabs" style={{ marginBottom: 0, alignSelf: 'flex-start' }}>
            <button type="button" className={`tab-btn ${activeTab === 'profile' ? 'active' : ''}`} onClick={() => setActiveTab('profile')}><User size={15} /> Profile Details</button>
            <button type="button" className={`tab-btn ${activeTab === 'history' ? 'active' : ''}`} onClick={() => setActiveTab('history')}><FileText size={15} /> Academic History</button>
            <button type="button" className={`tab-btn ${activeTab === 'fin_history' ? 'active' : ''}`} onClick={() => setActiveTab('fin_history')}><AlertTriangle size={15} /> Financial Status</button>
            <button type="button" className={`tab-btn ${activeTab === 'scholarships' ? 'active' : ''}`} onClick={() => setActiveTab('scholarships')}><Medal size={15} /> Scholarships</button>
          </div>

          {activeTab === 'profile' && (
            <div className="stack-md animate-fade-in">
              <div className="kpi-grid kpi-grid-3" style={{ marginBottom: 0 }}>
                <div className="kpi-card">
                  <span className="kpi-label"><GraduationCap size={13} style={{ verticalAlign: '-2px', marginRight: 5 }} />College</span>
                  <div className="kpi-value" style={{ fontSize: '1.15rem' }}>{profile.student.college || '—'}</div>
                </div>
                <div className="kpi-card">
                  <span className="kpi-label"><FileText size={13} style={{ verticalAlign: '-2px', marginRight: 5 }} />Program</span>
                  <div className="kpi-value" style={{ fontSize: '1.15rem' }}>{profile.student.program || '—'}</div>
                </div>
                <div className="kpi-card">
                  <span className="kpi-label"><DollarSign size={13} style={{ verticalAlign: '-2px', marginRight: 5 }} />Price / Credit Hour</span>
                  <div className="kpi-value" style={{ fontSize: '1.15rem' }}>{profile.student.price_per_hr ? `${profile.student.price_per_hr.toLocaleString()} EGP` : '—'}</div>
                </div>
              </div>

              <div className="form-grid cols-2">
                <div className="card">
                  <div className="card-header">
                    <h3 className="card-title"><Mail size={16} /> Contact Details</h3>
                  </div>
                  <div className="exp-detail-row"><strong>Email</strong> <span>{profile.student.email || '—'}</span></div>
                  <div className="exp-detail-row"><strong>Mobile</strong> <span>{profile.student.mobile || '—'}</span></div>
                  <div className="exp-detail-row"><strong>Admit Year</strong> <span>{profile.student.admit_year || '—'}</span></div>
                </div>

                <div className="card">
                  <div className="card-header">
                    <h3 className="card-title"><User size={16} /> Identification</h3>
                  </div>
                  <div className="exp-detail-row"><strong>National ID</strong> <span>{profile.student.national_id || '—'}</span></div>
                  <div className="exp-detail-row"><strong>Nationality</strong> <span>{profile.student.nationality || '—'}</span></div>
                  <div className="exp-detail-row"><strong>Birth Date</strong> <span>{profile.student.birth_date || '—'}</span></div>
                </div>

                <div className="card">
                  <div className="card-header">
                    <h3 className="card-title"><HeartHandshake size={16} /> Sponsorship</h3>
                  </div>
                  {profile.student.is_sponsored ? (
                    <div><b>Sponsored Student</b> (By: {profile.student.sponsor_name})</div>
                  ) : (
                    <div className="text-muted">None</div>
                  )}
                </div>

                <div className="card">
                  <div className="card-header">
                    <h3 className="card-title"><Users size={16} /> Sibling</h3>
                  </div>
                  {profile.student.sibling_id ? (
                    <div className="row-between">
                      <b>Sibling ID: {profile.student.sibling_id}</b>
                      <button type="button" className="btn-secondary btn-sm" onClick={() => profile.student.sibling_id && loadProfile(Number(profile.student.sibling_id))}>Jump to Sibling</button>
                    </div>
                  ) : (
                    <div className="text-muted">None</div>
                  )}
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

                      <div className="form-grid cols-3">
                        <div className="form-group">
                          <label>Full Name</label>
                          <input type="text" value={editData.name || ''} onChange={e => setEditData({...editData, name: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label>College</label>
                          <select value={editData.college || ''} onChange={e => setEditData({...editData, college: e.target.value})}>
                            <option value="">-- Select --</option>
                            {validColleges.map(c => <option key={c} value={c}>{c}</option>)}
                          </select>
                        </div>
                        <div className="form-group">
                          <label>Price/Hr (EGP)</label>
                          <input type="number" value={editData.price_per_hr || ''} onChange={e => setEditData({...editData, price_per_hr: parseFloat(e.target.value)})} />
                        </div>
                        <div className="form-group">
                          <label>Email</label>
                          <input type="email" value={editData.email || ''} onChange={e => setEditData({...editData, email: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label>Mobile</label>
                          <input type="text" value={editData.mobile || ''} onChange={e => setEditData({...editData, mobile: e.target.value})} />
                        </div>
                        <div className="form-group">
                          <label>Program</label>
                          <input type="text" value={editData.program || ''} onChange={e => setEditData({...editData, program: e.target.value})} />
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
            <div className="card stack-md animate-fade-in">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Academic Status History</h3>
              </div>
              {profile.status_history.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Status</th></tr></thead>
                    <tbody>
                      {profile.status_history.map((s, idx) => (
                        <tr key={idx}>
                          <td>{s.term}</td>
                          <td>{s.year}</td>
                          <td><span className="badge" style={{ ...(STATUS_COLORS[s.status] ? Object.fromEntries(STATUS_COLORS[s.status].split(';').filter(Boolean).map(st => st.split(':').map(v => v.trim()))) : {}) }}>{s.status}</span></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted">No status history yet.</p>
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
            <div className="card stack-md animate-fade-in">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Financial Status History</h3>
              </div>
              {profile.financial_history && profile.financial_history.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Status</th><th>Comment</th><th>Date</th><th>User</th></tr></thead>
                    <tbody>
                      {profile.financial_history.map((h, idx) => (
                        <tr key={idx}>
                          <td>{h.term}</td>
                          <td>{h.year}</td>
                          <td>
                            <span className={`badge ${h.status === 'Good Standing' || h.status === 'Cleared' ? 'badge-success' : h.status === 'Financial Hold' ? 'badge-danger' : 'badge-info'}`}>
                              {h.status}
                            </span>
                          </td>
                          <td>{h.comment}</td>
                          <td>{new Date(h.created_at).toLocaleString()}</td>
                          <td>{h.created_by}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted">No financial status history found. Student is implicitly in Good Standing.</p>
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
            <div className="card stack-md animate-fade-in">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Scholarships (All Terms)</h3>
              </div>
              {profile.scholarships.length > 0 ? (
                <div className="table-wrapper">
                  <table className="data-table">
                    <thead><tr><th>Term</th><th>Year</th><th>Scholarship</th><th className="num-col">Percentage</th><th>Status</th></tr></thead>
                    <tbody>
                      {profile.scholarships.map((s, idx) => (
                        <tr key={idx}>
                          <td>{s.term}</td>
                          <td>{s.year}</td>
                          <td>{s.name}</td>
                          <td className="num-col">{s.percentage.toFixed(1)}%</td>
                          <td><span className={`badge ${s.is_active ? 'badge-active' : 'badge-inactive'}`}>{s.is_active ? 'Active' : 'Inactive'}</span></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-muted">No scholarships found for this student.</p>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
