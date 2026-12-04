import React, { useState, useEffect, useCallback } from 'react';
import { Shield, Users, Wrench, Settings, FileText, Upload, UserPlus, Plus, Trash2, User, Sparkles, Percent, Download, PieChart as PieChartIcon, Activity } from 'lucide-react';
import DataTable from 'react-data-table-component';
import { PieChart, Pie, Cell, BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from 'recharts';
import './Admin.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';

interface SystemUserItem {
  id: number;
  username: string;
  role: string;
  is_active: boolean;
}

interface AuditLogItem {
  id: number;
  time: string;
  user: string;
  action: string;
  target: string;
  detail: string;
}

type LookupKey = 'VALID_COLLEGES' | 'VALID_TERMS' | 'VALID_STATUSES';
type LookupSettings = Record<LookupKey, string[]>;

interface ScholarshipTypeItem {
  id: number;
  name: string;
}

interface ScholarshipMappingItem {
  id: number;
  charge_code: string;
  scholarship_type_name: string;
}

const COLORS = ['#0d47a1', '#00897b', '#fb8c00', '#5e35b1', '#e53935'];

export default function Admin() {
  const { refreshLookups } = useLookups();
  const { toast, confirm } = useToast();
  const [activeTab, setActiveTab] = useState('users');
  const [users, setUsers] = useState<SystemUserItem[]>([]);
  const [logs, setLogs] = useState<AuditLogItem[]>([]);
  const [settings, setSettings] = useState<LookupSettings | null>(null);
  
  // New user state
  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newRole, setNewRole] = useState('Editor');

  const [scholarshipMappings, setScholarshipMappings] = useState<ScholarshipMappingItem[]>([]);
  const [scholarshipTypes, setScholarshipTypes] = useState<ScholarshipTypeItem[]>([]);
  
  // New lookup inputs
  const [newCollege, setNewCollege] = useState('');
  const [newTerm, setNewTerm] = useState('');
  const [newStatus, setNewStatus] = useState('');
  const [newScholarship, setNewScholarship] = useState('');
  const [newMappingCode, setNewMappingCode] = useState('');
  const [newMappingType, setNewMappingType] = useState('');

  const fetchUsers = useCallback(async () => {
    try {
      const res = await api.get<SystemUserItem[]>('/api/admin/users');
      setUsers(res.data);
    } catch (e) {
      console.error(e);
    }
  }, []);

  const fetchLogs = useCallback(async () => {
    try {
      const res = await api.get<{ items?: AuditLogItem[] } | AuditLogItem[]>('/api/admin/audit-logs');
      const items = Array.isArray(res.data) ? res.data : (res.data.items || []);
      setLogs(items);
    } catch (e) {
      console.error(e);
    }
  }, []);

  const fetchMappings = useCallback(async () => {
    try {
      const res = await api.get<ScholarshipMappingItem[]>('/api/lookups/scholarship_mappings');
      setScholarshipMappings(res.data);
    } catch (e) {
      console.error("Failed to fetch mappings", e);
    }
  }, []);

  const fetchSettings = useCallback(async () => {
    try {
      const [lookupsRes, schRes] = await Promise.all([
        api.get<LookupSettings>('/api/lookups/manage'),
        api.get<ScholarshipTypeItem[]>('/api/lookups/scholarship_types')
      ]);
      setSettings(lookupsRes.data);
      setScholarshipTypes(schRes.data);
    } catch (e) {
      console.error(e);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const loadAll = async () => {
      if (!active) return;
      await Promise.all([fetchUsers(), fetchLogs(), fetchSettings(), fetchMappings()]);
    };
    void loadAll();
    return () => { active = false; };
  }, [fetchUsers, fetchLogs, fetchSettings, fetchMappings]);

  const saveList = async (key: LookupKey, values: string[]) => {
    try {
      await api.put(`/api/lookups/manage/${key}`, { values });
      setSettings((prev) => (prev ? { ...prev, [key]: values } : prev));
      void refreshLookups();
      toast.success('System setting updated.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, `Failed to save ${key}.`));
    }
  };

  const handleAddLookup = (key: LookupKey, newValue: string, setter: React.Dispatch<React.SetStateAction<string>>) => {
    if (!newValue.trim() || !settings) return;
    if (settings[key].includes(newValue.trim())) {
      toast.warning("Item already exists!");
      return;
    }
    const newList = [...settings[key], newValue.trim()];
    void saveList(key, newList);
    setter('');
  };

  const handleDeleteLookup = async (key: LookupKey, itemToRemove: string) => {
    if (!settings) return;
    const ok = await confirm({
      title: 'Remove Lookup Item?',
      message: `Are you sure you want to remove '${itemToRemove}'?`,
      confirmLabel: 'Remove',
      variant: 'danger',
    });
    if (!ok) return;
    const newList = settings[key].filter((i: string) => i !== itemToRemove);
    void saveList(key, newList);
  };

  const handleAddScholarship = async () => {
    if (!newScholarship.trim()) return;
    try {
      const res = await api.post('/api/lookups/scholarship_types', { name: newScholarship.trim() });
      setScholarshipTypes(prev => [...prev, { id: res.data.id, name: res.data.name }]);
      setNewScholarship('');
      void refreshLookups();
      toast.success('Scholarship type added.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, "Failed to add scholarship"));
    }
  };

  const handleDeleteScholarship = async (id: number, name: string) => {
    const ok = await confirm({
      title: 'Delete Scholarship Type?',
      message: `Are you sure you want to delete '${name}'?`,
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/lookups/scholarship_types/${id}`);
      setScholarshipTypes(prev => prev.filter(s => s.id !== id));
      void refreshLookups();
      toast.success('Scholarship type deleted.');
    } catch {
      toast.error("Failed to delete scholarship type");
    }
  };

  const customStyles = {
    table: { style: { backgroundColor: 'transparent' } },
    header: { style: { backgroundColor: 'transparent', color: 'var(--text-primary)' } },
    headRow: { style: { backgroundColor: 'var(--surface-hover)', color: 'var(--text-secondary)', borderBottom: '1px solid var(--border-color)' } },
    headCells: { style: { fontSize: '0.85rem', fontWeight: 600, textTransform: 'uppercase' as const } },
    rows: {
      style: {
        backgroundColor: 'transparent',
        color: 'var(--text-primary)',
        borderBottom: '1px solid var(--border-color)',
        '&:hover': { backgroundColor: 'var(--surface-hover)' },
      },
    },
    pagination: {
      style: { backgroundColor: 'transparent', color: 'var(--text-secondary)', borderTop: '1px solid var(--border-color)' },
      pageButtonsStyle: { color: 'var(--text-primary)', fill: 'var(--text-primary)' }
    }
  };

  const createColumns = (key: LookupKey) => [
    { name: 'Value', selector: (row: { value: string }) => row.value, sortable: true, grow: 2 },
    {
      name: 'Actions',
      cell: (row: { value: string }) => (
        <button className="btn-icon text-danger" onClick={() => handleDeleteLookup(key, row.value)} title="Remove">
          <Trash2 size={16} />
        </button>
      ),
      button: true,
      width: '100px',
    }
  ];

  const schColumns = [
    { name: 'ID', selector: (row: ScholarshipTypeItem) => row.id, sortable: true, width: '80px' },
    { name: 'Scholarship Name', selector: (row: ScholarshipTypeItem) => row.name, sortable: true, grow: 2 },
    {
      name: 'Actions',
      cell: (row: ScholarshipTypeItem) => (
        <button className="btn-icon text-danger" onClick={() => handleDeleteScholarship(row.id, row.name)} title="Remove">
          <Trash2 size={16} />
        </button>
      ),
      button: true,
      width: '100px',
    }
  ];

  const handleUpdateUser = async (userId: number, role: string, isActive: boolean, password?: string) => {
    try {
      await api.put(`/api/admin/users/${userId}`, {
        role,
        is_active: isActive,
        password: password || undefined
      });
      toast.success('User updated successfully');
      void fetchUsers();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Failed to update user'));
    }
  };

  const handleCreateUser = async () => {
    if (!newUsername || !newPassword) {
      toast.warning("Username and Password required");
      return;
    }
    try {
      await api.post('/api/admin/users', {
        username: newUsername,
        password: newPassword,
        role: newRole
      });
      setNewUsername('');
      setNewPassword('');
      toast.success('User created successfully');
      void fetchUsers();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Failed to create user'));
    }
  };

  const runFix = async (endpoint: string) => {
    try {
      const res = await api.post(`/api/admin/fixes/${endpoint}`, {});
      toast.success(res.data.message);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Fix failed'));
    }
  };

  const handleBulkDimensions = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    
    const formData = new FormData();
    formData.append('file', file);
    
    try {
      const res = await api.post('/api/admin/fixes/bulk-dimensions', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      toast.success(res.data.message);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to upload file"));
    } finally {
      e.target.value = '';
    }
  };

  const handleUploadMappings = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    
    const formData = new FormData();
    formData.append('file', file);
    
    try {
      const res = await api.post('/api/lookups/scholarship_mappings/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      toast.success(res.data.message);
      void fetchMappings();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to upload file"));
    } finally {
      e.target.value = '';
    }
  };

  const handleAddMapping = async () => {
    if (!newMappingCode.trim() || !newMappingType) return;
    try {
      await api.post('/api/lookups/scholarship_mappings', {
        charge_code: newMappingCode.trim(),
        scholarship_type_id: parseInt(newMappingType)
      });
      setNewMappingCode('');
      setNewMappingType('');
      toast.success('Mapping added');
      void fetchMappings();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to add mapping"));
    }
  };

  const handleDeleteMapping = async (id: number) => {
    const ok = await confirm({
      title: 'Delete Mapping?',
      message: 'Are you sure you want to delete this scholarship charge-code mapping?',
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/lookups/scholarship_mappings/${id}`);
      toast.success('Mapping deleted');
      void fetchMappings();
    } catch {
      toast.error("Failed to delete mapping");
    }
  };

  const handleDownloadTemplate = async () => {
    try {
      const response = await api.get('/api/admin/fixes/template', {
        responseType: 'blob'
      });
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', 'D365_Students_Dimensions_Template.xlsx');
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch {
      toast.error("Failed to download template");
    }
  };

  // Prepare chart data
  const actionCounts = logs.reduce<Record<string, number>>((acc, log) => {
    acc[log.action] = (acc[log.action] || 0) + 1;
    return acc;
  }, {});
  const actionChartData = Object.keys(actionCounts).map(k => ({ name: k, value: actionCounts[k] }));

  const userCounts = logs.reduce<Record<string, number>>((acc, log) => {
    acc[log.user] = (acc[log.user] || 0) + 1;
    return acc;
  }, {});
  const userChartData = Object.keys(userCounts).map(k => ({ name: k, count: userCounts[k] })).sort((a,b) => b.count - a.count).slice(0,10);

  return (
    <div className="page-container admin-page">
      <div className="page-header">
        <h1><Shield size={28} style={{ marginRight: '10px' }} /> System Administration</h1>
        <p>Manage users, database health, system configs, and view audit logs.</p>
      </div>

      <div className="admin-tabs">
        <button className={`admin-tab ${activeTab === 'users' ? 'active' : ''}`} onClick={() => setActiveTab('users')}><Users size={18} /> Manage Users</button>
        <button className={`admin-tab ${activeTab === 'fixes' ? 'active' : ''}`} onClick={() => setActiveTab('fixes')}><Wrench size={18} /> Database Fixes</button>
        <button className={`admin-tab ${activeTab === 'settings' ? 'active' : ''}`} onClick={() => setActiveTab('settings')}><Settings size={18} /> System Settings</button>
        <button className={`admin-tab ${activeTab === 'audit' ? 'active' : ''}`} onClick={() => setActiveTab('audit')}><FileText size={18} /> Audit Logs</button>
      </div>

      {activeTab === 'users' && (
        <div className="animate-fade-in">
          <div className="glass-panel" style={{ padding: '24px', marginBottom: '24px' }}>
            <h3 style={{ marginTop: 0, display: 'flex', alignItems: 'center', gap: '8px' }}><UserPlus size={20}/> Add New User</h3>
            <div style={{ display: 'flex', gap: '15px', alignItems: 'flex-end', flexWrap: 'wrap' }}>
              <div className="form-group" style={{ flex: 1, minWidth: '200px' }}>
                <label>Username</label>
                <input type="text" value={newUsername} onChange={e => setNewUsername(e.target.value)} />
              </div>
              <div className="form-group" style={{ flex: 1, minWidth: '200px' }}>
                <label>Password</label>
                <input type="password" value={newPassword} onChange={e => setNewPassword(e.target.value)} />
              </div>
              <div className="form-group" style={{ flex: 1, minWidth: '150px' }}>
                <label>Role</label>
                <select value={newRole} onChange={e => setNewRole(e.target.value)}>
                  <option value="Admin">Admin</option>
                  <option value="Editor">Editor</option>
                  <option value="Viewer">Viewer</option>
                </select>
              </div>
              <button className="btn-primary" onClick={handleCreateUser} style={{ height: '42px', marginBottom: '4px' }}>Create User</button>
            </div>
          </div>

          <h3 style={{ marginTop: '30px' }}>Existing Users</h3>
          <div className="users-grid">
            {users.map(u => (
              <div key={u.id} className="user-card">
                <div className="user-header">
                  <div className="user-title">
                    <User size={18} style={{ color: 'var(--primary-color)' }} /> {u.username}
                  </div>
                  <span className={`badge ${u.is_active ? 'badge-active' : 'badge-inactive'}`}>
                    {u.is_active ? 'Active' : 'Disabled'}
                  </span>
                </div>
                
                <div className="user-form-grid">
                  <div className="form-group" style={{ marginBottom: 0 }}>
                    <label>Role</label>
                    <select 
                      defaultValue={u.role} 
                      onChange={(e) => handleUpdateUser(u.id, e.target.value, u.is_active)}
                    >
                      <option value="Admin">Admin</option>
                      <option value="Editor">Editor</option>
                      <option value="Viewer">Viewer</option>
                    </select>
                  </div>
                  
                  <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginTop: '5px' }}>
                    <input 
                      type="checkbox" 
                      id={`active-${u.id}`} 
                      defaultChecked={u.is_active}
                      onChange={(e) => handleUpdateUser(u.id, u.role, e.target.checked)}
                    />
                    <label htmlFor={`active-${u.id}`} style={{ margin: 0, cursor: 'pointer' }}>Account Active</label>
                  </div>
                  
                  <div className="form-group" style={{ marginTop: '10px', marginBottom: 0 }}>
                    <label>Reset Password (leave blank to keep current)</label>
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <input 
                        type="password" 
                        placeholder="New Password" 
                        id={`pwd-${u.id}`}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            const val = (e.target as HTMLInputElement).value;
                            if (val) handleUpdateUser(u.id, u.role, u.is_active, val);
                          }
                        }}
                      />
                      <button 
                        className="btn-secondary" 
                        onClick={() => {
                          const val = (document.getElementById(`pwd-${u.id}`) as HTMLInputElement).value;
                          if (val) handleUpdateUser(u.id, u.role, u.is_active, val);
                        }}
                      >Save</button>
                    </div>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {activeTab === 'fixes' && (
        <div className="animate-fade-in">
          <div className="fix-card">
            <div className="fix-header">
              <Sparkles size={20} style={{ color: 'var(--primary-color)' }} />
              <h3>College Name Normalisation</h3>
            </div>
            <p style={{ color: 'var(--text-secondary)', marginBottom: '15px' }}>Strips whitespace and uppercases all college codes in the students table.</p>
            <button className="btn-primary" onClick={() => runFix('college-names')}>Run Fix</button>
          </div>

          <div className="fix-card">
            <div className="fix-header">
              <Percent size={20} style={{ color: 'var(--primary-color)' }} />
              <h3>Scholarship Percentage Normalisation</h3>
            </div>
            <p style={{ color: 'var(--text-secondary)', marginBottom: '15px' }}>Converts any percentage stored as a decimal (0.60 → 60.0) to 0–100 format.</p>
            <button className="btn-primary" onClick={() => runFix('scholarships')}>Normalise Percentages</button>
          </div>

          <div className="fix-card">
            <div className="fix-header">
              <Wrench size={20} style={{ color: 'var(--primary-color)' }} />
              <h3>Bulk Update: Financial Dimensions (D365)</h3>
            </div>
            <p style={{ color: 'var(--text-secondary)', marginBottom: '15px' }}>Download the verified Excel template, fill your data, and upload it back to sync with the database.</p>
            
            <button className="btn-secondary" style={{ marginBottom: '20px' }} onClick={handleDownloadTemplate}>
              <Download size={16} /> Download Verified Excel Template
            </button>

            <label htmlFor="dim-upload" className="upload-zone" style={{ display: 'block' }}>
              <Upload size={32} style={{ color: '#3b82f6', marginBottom: '10px' }} />
              <div style={{ fontWeight: 'bold' }}>Click to Browse Excel File (.xlsx)</div>
              <div style={{ fontSize: '12px', color: 'gray', marginTop: '5px' }}>Data will be processed and saved automatically</div>
            </label>
            <input 
              type="file" 
              id="dim-upload" 
              accept=".xlsx" 
              style={{ display: 'none' }}
              onChange={handleBulkDimensions}
            />
          </div>
        </div>
      )}

      {activeTab === 'settings' && settings && (
        <div className="animate-fade-in lookups-grid" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: '24px' }}>
          <div style={{ gridColumn: '1 / -1', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(450px, 1fr))', gap: '24px' }}>
            <section className="glass-panel" style={{ padding: '24px', display: 'flex', flexDirection: 'column', height: '100%' }}>
              <div className="page-header" style={{ marginBottom: '20px' }}>
                <h3 style={{ margin: 0 }}>Scholarship Types</h3>
              </div>
              <div style={{ display: 'flex', gap: '10px', marginBottom: '15px' }}>
                <input 
                  type="text" 
                  placeholder="New Scholarship Type (e.g. SCH: Excellence %)" 
                  value={newScholarship} 
                  onChange={e => setNewScholarship(e.target.value)} 
                  onKeyDown={e => e.key === 'Enter' && handleAddScholarship()}
                  style={{ flex: 1, maxWidth: '400px' }}
                />
                <button className="btn-primary" onClick={handleAddScholarship} style={{ padding: '0 20px' }}>
                  <Plus size={16} /> Add
                </button>
              </div>
              <div style={{ border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px' }}>
                <DataTable
                  columns={schColumns}
                  data={scholarshipTypes}
                  customStyles={customStyles}
                  pagination
                  paginationPerPage={5}
                  paginationRowsPerPageOptions={[5, 10, 20]}
                  noHeader
                />
              </div>
            </section>

            <section className="glass-panel" style={{ padding: '24px', display: 'flex', flexDirection: 'column', height: '100%' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
              <h3 style={{ margin: 0 }}>Scholarship Mappings</h3>
              <div>
                <label htmlFor="mapping-upload" className="btn-secondary" style={{ display: 'inline-flex', alignItems: 'center', gap: '8px', cursor: 'pointer', padding: '8px 16px', borderRadius: '8px' }}>
                  <Upload size={16} />
                  <span>Bulk Upload (.xlsx)</span>
                </label>
                <input 
                  type="file" 
                  id="mapping-upload" 
                  accept=".xlsx, .xls" 
                  style={{ display: 'none' }}
                  onChange={handleUploadMappings}
                />
              </div>
            </div>
            
            <div style={{ display: 'flex', gap: '10px', marginBottom: '15px' }}>
              <input 
                type="text" 
                placeholder="Charge Code (e.g. MeritHiScl)" 
                value={newMappingCode} 
                onChange={e => setNewMappingCode(e.target.value)} 
                onKeyDown={e => e.key === 'Enter' && handleAddMapping()}
                style={{ flex: 1, maxWidth: '300px' }}
              />
              <select 
                value={newMappingType} 
                onChange={e => setNewMappingType(e.target.value)}
                style={{ flex: 1, maxWidth: '400px', padding: '10px', borderRadius: '8px', border: '1px solid rgba(255,255,255,0.2)', background: 'var(--bg-color)', color: 'var(--text-color)' }}
              >
                <option value="">-- Select Scholarship Category --</option>
                {scholarshipTypes.map((st) => (
                  <option key={st.id} value={st.id}>{st.name}</option>
                ))}
              </select>
              <button className="btn-primary" onClick={handleAddMapping} style={{ padding: '0 20px' }}>
                <Plus size={16} /> Add
              </button>
            </div>
            
            <div style={{ border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px' }}>
              <DataTable
                columns={[
                  { name: 'Charge Code', selector: (row: ScholarshipMappingItem) => row.charge_code, sortable: true },
                  { name: 'Scholarship Category', selector: (row: ScholarshipMappingItem) => row.scholarship_type_name, sortable: true },
                  { 
                    name: 'Actions', 
                    cell: (row: ScholarshipMappingItem) => (
                      <button 
                        onClick={() => handleDeleteMapping(row.id)}
                        style={{ background: 'none', border: 'none', color: '#dc2626', cursor: 'pointer' }}
                        title="Delete Mapping"
                      >
                        <Trash2 size={16} />
                      </button>
                    ),
                    width: '100px',
                    center: true
                  }
                ]}
                data={scholarshipMappings}
                customStyles={customStyles}
                pagination
                paginationPerPage={5}
                paginationRowsPerPageOptions={[5, 10, 20]}
                noHeader
              />
            </div>
          </section>
        </div>

        <section className="glass-panel" style={{ padding: '24px', display: 'flex', flexDirection: 'column', height: '100%' }}>
            <h3 style={{ margin: '0 0 20px 0' }}>Registered Colleges</h3>
            <div style={{ display: 'flex', gap: '10px', marginBottom: '15px' }}>
              <input 
                type="text" 
                placeholder="New College (e.g. ENG)" 
                value={newCollege} 
                onChange={e => setNewCollege(e.target.value)} 
                onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}
                style={{ flex: 1 }}
              />
              <button className="btn-primary" onClick={() => handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}>
                <Plus size={16} /> Add
              </button>
            </div>
            <div style={{ border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', maxHeight: '400px', overflowY: 'auto' }}>
              <DataTable
                columns={createColumns('VALID_COLLEGES')}
                data={(settings.VALID_COLLEGES || []).map((v: string) => ({ value: v }))}
                customStyles={customStyles}
                noHeader
              />
            </div>
          </section>

          <section className="glass-panel" style={{ padding: '24px', display: 'flex', flexDirection: 'column', height: '100%' }}>
            <h3 style={{ margin: '0 0 20px 0' }}>Academic Terms</h3>
            <div style={{ display: 'flex', gap: '10px', marginBottom: '15px' }}>
              <input 
                type="text" 
                placeholder="New Term (e.g. Winter)" 
                value={newTerm} 
                onChange={e => setNewTerm(e.target.value)} 
                onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}
                style={{ flex: 1 }}
              />
              <button className="btn-primary" onClick={() => handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}>
                <Plus size={16} /> Add
              </button>
            </div>
            <div style={{ border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', maxHeight: '400px', overflowY: 'auto' }}>
              <DataTable
                columns={createColumns('VALID_TERMS')}
                data={(settings.VALID_TERMS || []).map((v: string) => ({ value: v }))}
                customStyles={customStyles}
                noHeader
              />
            </div>
          </section>

          <section className="glass-panel" style={{ padding: '24px', display: 'flex', flexDirection: 'column', height: '100%' }}>
            <h3 style={{ margin: '0 0 20px 0' }}>Student Statuses</h3>
            <div style={{ display: 'flex', gap: '10px', marginBottom: '15px' }}>
              <input 
                type="text" 
                placeholder="New Status (e.g. Graduated)" 
                value={newStatus} 
                onChange={e => setNewStatus(e.target.value)} 
                onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}
                style={{ flex: 1 }}
              />
              <button className="btn-primary" onClick={() => handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}>
                <Plus size={16} /> Add
              </button>
            </div>
            <div style={{ border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px', maxHeight: '400px', overflowY: 'auto' }}>
              <DataTable
                columns={createColumns('VALID_STATUSES')}
                data={(settings.VALID_STATUSES || []).map((v: string) => ({ value: v }))}
                customStyles={customStyles}
                noHeader
              />
            </div>
          </section>

        </div>
      )}

      {activeTab === 'audit' && (
        <div className="animate-fade-in">
          <div className="audit-stats">
            <div className="audit-chart-container">
              <h4 style={{ textAlign: 'center', margin: '0 0 15px 0', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px' }}>
                <PieChartIcon size={17} style={{ color: 'var(--primary-color)' }} /> Logs Count by Action Type
              </h4>
              <ResponsiveContainer width="100%" height="90%">
                <PieChart>
                  <Pie
                    data={actionChartData}
                    cx="50%"
                    cy="50%"
                    innerRadius={60}
                    outerRadius={100}
                    paddingAngle={5}
                    dataKey="value"
                  >
                    {actionChartData.map((_, index) => (
                      <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip contentStyle={{ background: '#1a1f2e', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px' }} />
                  <Legend verticalAlign="bottom" height={36}/>
                </PieChart>
              </ResponsiveContainer>
            </div>
            
            <div className="audit-chart-container">
              <h4 style={{ textAlign: 'center', margin: '0 0 15px 0', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px' }}>
                <Activity size={17} style={{ color: 'var(--primary-color)' }} /> User Activity Volume
              </h4>
              <ResponsiveContainer width="100%" height="90%">
                <BarChart data={userChartData} layout="vertical" margin={{ top: 5, right: 30, left: 20, bottom: 5 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.05)" />
                  <XAxis type="number" stroke="rgba(255,255,255,0.5)" />
                  <YAxis dataKey="name" type="category" stroke="rgba(255,255,255,0.5)" width={80} />
                  <Tooltip contentStyle={{ background: '#1a1f2e', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '8px' }} cursor={{fill: 'rgba(255,255,255,0.05)'}}/>
                  <Bar dataKey="count" fill="#00897b" radius={[0, 4, 4, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>

          <div className="audit-table-wrapper">
            <table className="audit-table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>User</th>
                  <th>Action</th>
                  <th>Target</th>
                  <th>Detail</th>
                </tr>
              </thead>
              <tbody>
                {logs.map((l) => (
                  <tr key={l.id}>
                    <td style={{ whiteSpace: 'nowrap' }}>{new Date(l.time).toLocaleString()}</td>
                    <td>{l.user}</td>
                    <td><span style={{ background: 'rgba(255,255,255,0.1)', padding: '3px 8px', borderRadius: '4px', fontSize: '12px' }}>{l.action}</span></td>
                    <td>{l.target}</td>
                    <td>{l.detail}</td>
                  </tr>
                ))}
                {logs.length === 0 && <tr><td colSpan={5} style={{ textAlign: 'center', color: 'gray' }}>No audit logs found.</td></tr>}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
