import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { Search, Download, FileText, Medal, Edit3, Save, User, Users, GraduationCap, Mail, HeartHandshake, AlertTriangle, Calculator, DollarSign, Unlock } from 'lucide-react';
import './StudentExplorer.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isEditorOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';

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
    <div className="page-container explorer-page animate-fade-in">
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <div>
          <h1><Search size={28} style={{ marginRight: '10px' }} /> Student Data Explorer</h1>
          <p>Comprehensive CRM view for individual student profiles, financials, and master data.</p>
        </div>
        <button className="btn-secondary" onClick={async () => {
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
        }}><Download size={18}/> Export All Students</button>
      </div>

      <div className="glass-panel" style={{ padding: '24px', marginBottom: '24px', position: 'relative', zIndex: 50 }}>
        <div className="form-group" style={{ marginBottom: 0 }}>
          <label>Search Student ID, Name, or Email</label>
          <form onSubmit={handleSearchSubmit} style={{ display: 'flex', gap: '10px' }}>
          <div style={{ flex: 1, position: 'relative', display: 'flex', alignItems: 'center' }}>
            <input 
              type="text" 
              placeholder="e.g. 211001234, 'Ahmed', or email@nu.edu.eg" 
              value={searchQuery}
              onChange={e => setSearchQuery(e.target.value)}
              style={{ width: '100%', padding: '12px 15px', borderRadius: '8px', border: '1px solid var(--border-color)', fontSize: '15px' }}
            />
          </div>
          <button type="submit" className="btn-primary" disabled={isSearching}>
            {isSearching ? <div className="spinner-small" style={{ borderColor: 'white', borderRightColor: 'transparent', width: '16px', height: '16px' }}></div> : "Search"}
          </button>
        </form>
        </div>
        
        {searchResults.length > 0 && (
          <div style={{ position: 'absolute', top: '100%', left: '24px', right: '24px', background: 'var(--surface-color)', border: '1px solid var(--border-color)', borderRadius: '8px', zIndex: 10, maxHeight: '300px', overflowY: 'auto', boxShadow: '0 10px 25px rgba(0,0,0,0.1)' }}>
            {searchResults.map(s => (
              <div 
                key={s.id} 
                onClick={() => loadProfile(s.id)}
                style={{ padding: '12px 20px', borderBottom: '1px solid var(--border-color)', cursor: 'pointer', display: 'flex', justifyContent: 'space-between', transition: 'var(--transition)' }}
                onMouseOver={e => (e.currentTarget.style.background = 'var(--surface-hover)')}
                onMouseOut={e => (e.currentTarget.style.background = 'transparent')}
              >
                <div style={{ fontWeight: 'bold', color: 'var(--text-primary)' }}>{s.id} - {s.name}</div>
                <div style={{ color: 'var(--text-secondary)' }}>{s.email}</div>
              </div>
            ))}
          </div>
        )}
      </div>

      {profile && (
        <div className="animate-fade-in">
          {/* Premium Header */}
          <div className="premium-header">
            <div className="avatar-wrapper">
              <div className="premium-avatar">{getInitials(profile.student.name)}</div>
              <div className="student-identity">
                <div style={{ display: 'flex', alignItems: 'center', gap: '15px' }}>
                    <h2 style={{ margin: 0 }}>{profile.student.name}</h2>
                    {profile.financial_status === 'Financial Hold' && (
                        <div style={{ background: '#dc3545', color: 'white', padding: '4px 12px', borderRadius: '50px', fontSize: '12px', fontWeight: 'bold', display: 'flex', alignItems: 'center', gap: '6px', letterSpacing: '0.5px' }}>
                            <AlertTriangle size={14} /> FINANCIAL HOLD
                        </div>
                    )}
                </div>
                <p>🆔 Student ID: <b>{profile.student.id}</b> &nbsp;|&nbsp; admit: {profile.student.admit_year}</p>
              </div>
            </div>
            
            <div className="balance-wrapper">
              <div className="status-pill" style={{ ...(STATUS_COLORS[profile.status] ? Object.fromEntries(STATUS_COLORS[profile.status].split(';').filter(Boolean).map(s => s.split(':').map(v => v.trim()))) : { backgroundColor: '#e2e3e5', color: '#383d41' }) }}>
                ● {profile.status}
              </div>
            </div>
          </div>
          
          {profile.financial_status === 'Financial Hold' && (
            <div style={{ padding: '15px 20px', background: '#fff3cd', borderLeft: '5px solid #ffc107', borderRadius: '8px', marginBottom: '24px', display: 'flex', alignItems: 'center', gap: '15px', boxShadow: '0 4px 15px rgba(255, 193, 7, 0.15)' }}>
              <AlertTriangle size={28} color="#856404" />
              <div>
                <strong style={{ color: '#856404', fontSize: '16px', display: 'block', marginBottom: '4px' }}>Financial Hold Active</strong>
                <div style={{ color: '#856404', fontSize: '14px', opacity: 0.9 }}>This student is strictly prohibited from registering for new semesters.</div>
              </div>
            </div>
          )}

          {/* Quick Actions */}
          <div style={{ display: 'flex', gap: '12px', marginBottom: '24px', flexWrap: 'wrap' }}>
            <button className="btn-secondary" style={{ flex: 1, minWidth: '170px', justifyContent: 'center' }} onClick={() => navigate(`/statement?sid=${profile.student.id}`)}>
              <FileText size={18}/> Statement of Account
            </button>
            <button className="btn-secondary" style={{ flex: 1, minWidth: '170px', justifyContent: 'center' }} onClick={() => navigate(`/scholarships?sid=${profile.student.id}`)}>
              <Medal size={18}/> Scholarships
            </button>
            {canEdit && (
              <button className="btn-secondary" style={{ flex: 1, minWidth: '170px', justifyContent: 'center' }} onClick={() => navigate(`/operations?sid=${profile.student.id}`)}>
                <Calculator size={18}/> Post Transaction
              </button>
            )}
            <button className="btn-secondary" style={{ flex: 1, minWidth: '170px', justifyContent: 'center' }} onClick={() => {
              const csv = `Student ID,Name,College,Program,Email,Mobile\n${profile.student.id},"${profile.student.name}","${profile.student.college}","${profile.student.program}","${profile.student.email}","${profile.student.mobile}"`;
              const url = window.URL.createObjectURL(new Blob([csv]));
              const a = document.createElement('a'); a.href = url; a.download = `Student_${profile.student.id}_Profile.csv`; a.click();
            }}>
              <Download size={18}/> Export Profile CSV
            </button>
          </div>

          {/* Tabs */}
          <div className="admin-tabs">
            <button className={`admin-tab ${activeTab === 'profile' ? 'active' : ''}`} onClick={() => setActiveTab('profile')}><User size={18} /> Profile Details</button>
            <button className={`admin-tab ${activeTab === 'history' ? 'active' : ''}`} onClick={() => setActiveTab('history')}><FileText size={18} /> Academic History</button>
            <button className={`admin-tab ${activeTab === 'fin_history' ? 'active' : ''}`} onClick={() => setActiveTab('fin_history')}><AlertTriangle size={18} /> Financial Status</button>
            <button className={`admin-tab ${activeTab === 'scholarships' ? 'active' : ''}`} onClick={() => setActiveTab('scholarships')}><Medal size={18} /> Scholarships</button>
          </div>



          {activeTab === 'profile' && (
            <div className="animate-fade-in">
              <div className="info-card-grid">
                <div className="info-card">
                  <span className="info-card-label"><GraduationCap size={14}/> College</span>
                  <span className="info-card-value">{profile.student.college || '—'}</span>
                </div>
                <div className="info-card">
                  <span className="info-card-label"><FileText size={14}/> Program</span>
                  <span className="info-card-value">{profile.student.program || '—'}</span>
                </div>
                <div className="info-card">
                  <span className="info-card-label"><DollarSign size={14}/> Price / Credit Hour</span>
                  <span className="info-card-value">{profile.student.price_per_hr ? `${profile.student.price_per_hr.toLocaleString()} EGP` : '—'}</span>
                </div>
              </div>

              <div className="details-grid">
                <div className="detail-box">
                  <h4><Mail size={18}/> Contact Details</h4>
                  <div className="detail-row"><b>Email</b> <span>{profile.student.email || '—'}</span></div>
                  <div className="detail-row"><b>Mobile</b> <span>{profile.student.mobile || '—'}</span></div>
                  <div className="detail-row"><b>Admit Year</b> <span>{profile.student.admit_year || '—'}</span></div>
                </div>
                
                <div className="detail-box">
                  <h4><User size={18}/> Identification</h4>
                  <div className="detail-row"><b>National ID</b> <span>{profile.student.national_id || '—'}</span></div>
                  <div className="detail-row"><b>Nationality</b> <span>{profile.student.nationality || '—'}</span></div>
                  <div className="detail-row"><b>Birth Date</b> <span>{profile.student.birth_date || '—'}</span></div>
                </div>
              </div>
              
              <div style={{ display: 'flex', gap: '20px', marginBottom: '20px' }}>
                <div className="glass-panel" style={{ flex: 1, padding: '20px', background: profile.student.is_sponsored ? 'rgba(59, 130, 246, 0.1)' : 'rgba(255,255,255,0.02)' }}>
                  <h4 style={{ margin: '0 0 10px 0', display: 'flex', alignItems: 'center', gap: '8px' }}><HeartHandshake size={18}/> Sponsorship</h4>
                  {profile.student.is_sponsored ? (
                    <div><b>Sponsored Student</b> (By: {profile.student.sponsor_name})</div>
                  ) : (
                    <div>None</div>
                  )}
                </div>
                <div className="glass-panel" style={{ flex: 1, padding: '20px', background: profile.student.sibling_id ? 'rgba(168, 85, 247, 0.1)' : 'rgba(255,255,255,0.02)' }}>
                  <h4 style={{ margin: '0 0 10px 0', display: 'flex', alignItems: 'center', gap: '8px' }}><Users size={18}/> Sibling</h4>
                  {profile.student.sibling_id ? (
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <b>Sibling ID: {profile.student.sibling_id}</b>
                      <button className="btn-secondary" style={{ padding: '4px 10px', fontSize: '12px' }} onClick={() => profile.student.sibling_id && loadProfile(Number(profile.student.sibling_id))}>Jump to Sibling</button>
                    </div>
                  ) : (
                    <div>None</div>
                  )}
                </div>
              </div>
              
              {profile.student.general_notes && (
                <div style={{ padding: '15px', background: 'rgba(245, 158, 11, 0.1)', border: '1px solid rgba(245, 158, 11, 0.3)', borderRadius: '8px', marginBottom: '24px' }}>
                  <b style={{ color: '#f59e0b', display: 'flex', alignItems: 'center', gap: '5px' }}><FileText size={16}/> General Notes:</b>
                  <p style={{ margin: '5px 0 0 0' }}>{profile.student.general_notes}</p>
                </div>
              )}


              {/* Edit Master Data */}
              {canEdit && (
                <div style={{ marginBottom: '40px' }}>
                  <button className={`btn-${editMode ? 'primary' : 'secondary'}`} onClick={() => setEditMode(!editMode)}>
                    {editMode ? 'Cancel Editing' : <><Unlock size={15} /> Unlock Edit Mode</>}
                  </button>
                  
                  {editMode && (
                    <div className="master-data-form animate-fade-in">
                      <h3 style={{ marginTop: 0, display: 'flex', alignItems: 'center', gap: '8px', color: '#ffb300' }}><Edit3 size={20}/> Edit Master Data</h3>
                      
                      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: '15px', marginBottom: '15px' }}>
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
                      </div>
                      
                      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: '15px', marginBottom: '15px' }}>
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
                      </div>

                      <div style={{ display: 'grid', gridTemplateColumns: '1fr 2fr 1fr', gap: '15px', marginBottom: '15px', alignItems: 'center' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                          <input type="checkbox" id="is_sponsored" checked={editData.is_sponsored || false} onChange={e => setEditData({...editData, is_sponsored: e.target.checked})} />
                          <label htmlFor="is_sponsored" style={{ margin: 0, cursor: 'pointer' }}>Is Sponsored?</label>
                        </div>
                        <div className="form-group" style={{ marginBottom: 0 }}>
                          <label>Sponsor Name</label>
                          <input type="text" disabled={!editData.is_sponsored} value={editData.sponsor_name || ''} onChange={e => setEditData({...editData, sponsor_name: e.target.value})} />
                        </div>
                        <div className="form-group" style={{ marginBottom: 0 }}>
                          <label>Sibling ID</label>
                          <input type="text" value={editData.sibling_id || ''} onChange={e => setEditData({...editData, sibling_id: e.target.value})} />
                        </div>
                      </div>
                      
                      <div className="form-group">
                        <label>General Notes (Internal use)</label>
                        <textarea value={editData.general_notes || ''} onChange={e => setEditData({...editData, general_notes: e.target.value})} rows={3} style={{ width: '100%', background: 'var(--bg-color)', color: 'var(--text-primary)', border: '1px solid var(--border-color)', borderRadius: '8px', padding: '10px', fontFamily: 'inherit' }} />
                      </div>
                      
                      <button className="btn-primary" onClick={handleSaveMasterData} style={{ width: '100%', justifyContent: 'center' }}>
                        <Save size={18}/> Save Master Data Changes
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {activeTab === 'history' && (
            <div className="glass-panel animate-fade-in" style={{ padding: '24px', marginBottom: '24px' }}>
              <h3 style={{ marginTop: 0 }}>Academic Status History</h3>
              {profile.status_history.length > 0 ? (
                <table className="data-table">
                  <thead><tr><th>Term</th><th>Year</th><th>Status</th></tr></thead>
                  <tbody>
                    {profile.status_history.map((s, idx) => (
                      <tr key={idx}>
                        <td>{s.term}</td>
                        <td>{s.year}</td>
                        <td><span className="status-pill" style={{ padding: '4px 10px', fontSize: '11px', ...(STATUS_COLORS[s.status] ? Object.fromEntries(STATUS_COLORS[s.status].split(';').filter(Boolean).map(st => st.split(':').map(v => v.trim()))) : {}) }}>{s.status}</span></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <p style={{ color: 'gray' }}>No status history yet.</p>
              )}
              
              {canEdit && (
                <div style={{ marginTop: '20px', padding: '15px', border: '1px solid var(--border-color)', borderRadius: '8px' }}>
                  <h4 style={{ margin: '0 0 15px 0' }}>Update / Add Status</h4>
                  <div style={{ display: 'flex', gap: '15px', alignItems: 'flex-end', flexWrap: 'wrap' }}>
                    <div className="form-group" style={{ marginBottom: 0, flex: 1 }}>
                      <label>Term</label>
                      <select value={newStatus.term} onChange={e => setNewStatus({...newStatus, term: e.target.value})}>
                        {validTerms.map(t => <option key={t} value={t}>{t}</option>)}
                      </select>
                    </div>
                    <div className="form-group" style={{ marginBottom: 0, flex: 1 }}>
                      <label>Year</label>
                      <input type="number" value={newStatus.year} onChange={e => setNewStatus({...newStatus, year: parseInt(e.target.value)})} />
                    </div>
                    <div className="form-group" style={{ marginBottom: 0, flex: 1 }}>
                      <label>Status</label>
                      <select value={newStatus.status} onChange={e => setNewStatus({...newStatus, status: e.target.value})}>
                        {validStatuses.map(s => <option key={s} value={s}>{s}</option>)}
                      </select>
                    </div>
                    <button className="btn-primary" onClick={handleUpdateStatus}>Update</button>
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === 'fin_history' && (
            <div className="glass-panel animate-fade-in" style={{ padding: '24px', marginBottom: '24px' }}>
              <h3 style={{ marginTop: 0 }}>Financial Status History</h3>
              {profile.financial_history && profile.financial_history.length > 0 ? (
                <table className="data-table">
                  <thead><tr><th>Term</th><th>Year</th><th>Status</th><th>Comment</th><th>Date</th><th>User</th></tr></thead>
                  <tbody>
                    {profile.financial_history.map((h, idx) => (
                      <tr key={idx}>
                        <td>{h.term}</td>
                        <td>{h.year}</td>
                        <td>
                          <span className="badge" style={{ 
                            background: h.status === 'Good Standing' ? 'var(--success-transparent)' : (h.status === 'Financial Hold' ? 'var(--danger-transparent)' : 'var(--primary-transparent)'), 
                            color: h.status === 'Good Standing' ? 'var(--success-color)' : (h.status === 'Financial Hold' ? 'var(--danger-color)' : 'var(--primary-color)') 
                          }}>{h.status}</span>
                        </td>
                        <td>{h.comment}</td>
                        <td>{new Date(h.created_at).toLocaleString()}</td>
                        <td>{h.created_by}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <p style={{ color: 'var(--text-secondary)' }}>No financial status history found. Student is implicitly in Good Standing.</p>
              )}
              
              {canEdit && (
                <div style={{ marginTop: '20px', padding: '15px', border: '1px solid var(--border-color)', borderRadius: '8px' }}>
                  <h4 style={{ margin: '0 0 15px 0' }}>Update Financial Status</h4>
                  <div style={{ display: 'flex', gap: '15px', alignItems: 'flex-end', flexWrap: 'wrap' }}>
                    <div className="form-group" style={{ marginBottom: 0, minWidth: '100px' }}>
                      <label>Term</label>
                      <select value={newFinStatus.term} onChange={e => setNewFinStatus({...newFinStatus, term: e.target.value})}>
                        {validTerms.map(t => <option key={t} value={t}>{t}</option>)}
                      </select>
                    </div>
                    <div className="form-group" style={{ marginBottom: 0, width: '80px' }}>
                      <label>Year</label>
                      <input type="number" value={newFinStatus.year} onChange={e => setNewFinStatus({...newFinStatus, year: parseInt(e.target.value)})} />
                    </div>
                    <div className="form-group" style={{ marginBottom: 0, minWidth: '150px' }}>
                      <label>Status</label>
                      <select value={newFinStatus.status} onChange={e => setNewFinStatus({...newFinStatus, status: e.target.value})}>
                        <option value="Good Standing">Good Standing</option>
                        <option value="Financial Hold">Financial Hold</option>
                        <option value="Cleared">Cleared</option>
                      </select>
                    </div>
                    <div className="form-group" style={{ marginBottom: 0, flex: 1, minWidth: '200px' }}>
                      <label>Comment (Required)</label>
                      <input type="text" placeholder="Reason for hold or clearance..." value={newFinStatus.comment} onChange={e => setNewFinStatus({...newFinStatus, comment: e.target.value})} />
                    </div>
                    <button className="btn-primary" onClick={async () => {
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
                    }}>Update</button>
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === 'scholarships' && (
            <div className="animate-fade-in glass-panel" style={{ padding: '24px' }}>
              <h3 style={{ marginTop: 0 }}>Scholarships (All Terms)</h3>
              {profile.scholarships.length > 0 ? (
                <table className="data-table">
                  <thead><tr><th>Term</th><th>Year</th><th>Scholarship</th><th>Percentage</th><th>Status</th></tr></thead>
                  <tbody>
                    {profile.scholarships.map((s, idx) => (
                      <tr key={idx}>
                        <td>{s.term}</td>
                        <td>{s.year}</td>
                        <td>{s.name}</td>
                        <td>{s.percentage.toFixed(1)}%</td>
                        <td><span className={`badge ${s.is_active ? 'badge-active' : 'badge-inactive'}`}>{s.is_active ? 'Active' : 'Inactive'}</span></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <p style={{ color: 'gray' }}>No scholarships found for this student.</p>
              )}
            </div>
          )}

        </div>
      )}
    </div>
  );
}
