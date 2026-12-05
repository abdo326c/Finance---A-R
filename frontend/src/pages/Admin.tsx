import React, { useState, useEffect, useCallback } from 'react';
import { Users, Wrench, Settings, FileText, Upload, UserPlus, Plus, Trash2, User, Sparkles, Percent, Download, PieChart as PieChartIcon, Activity, Calendar } from 'lucide-react';
import DataTable from 'react-data-table-component';
import { PieChart, Pie, Cell, BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from 'recharts';
import './Admin.css';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import PageHeader from '../components/PageHeader';

interface SystemUserItem {
  id: string;
  username: string;
  email?: string;
  role: string;
  ar_role?: string;
  payments_role?: string;
  is_active: boolean;
  has_role?: boolean;
  last_sign_in_at?: string | null;
  is_primary_admin?: boolean;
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

const COLORS = ['#c2410c', '#ea580c', '#eab308', '#60a5fa', '#a78bfa'];

export default function Admin() {
  const { lookups, refreshLookups } = useLookups();
  const { toast, confirm } = useToast();
  const [activeTab, setActiveTab] = useState('users');
  const [users, setUsers] = useState<SystemUserItem[]>([]);
  const [logs, setLogs] = useState<AuditLogItem[]>([]);
  const [settings, setSettings] = useState<LookupSettings | null>(null);
  
  // New user state
  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newArRole, setNewArRole] = useState('viewer');
  const [newPaymentsRole, setNewPaymentsRole] = useState('viewer');

  const [scholarshipMappings, setScholarshipMappings] = useState<ScholarshipMappingItem[]>([]);
  const [scholarshipTypes, setScholarshipTypes] = useState<ScholarshipTypeItem[]>([]);
  
  // New lookup inputs
  const [newCollege, setNewCollege] = useState('');
  const [newTerm, setNewTerm] = useState('');
  const [newStatus, setNewStatus] = useState('');
  const [newScholarship, setNewScholarship] = useState('');
  const [newMappingCode, setNewMappingCode] = useState('');
  const [newMappingType, setNewMappingType] = useState('');

  // Active academic period form overrides
  const [activeAyInput, setActiveAyInput] = useState<string | null>(null);
  const [activeTermInput, setActiveTermInput] = useState<string | null>(null);
  const [savingPeriod, setSavingPeriod] = useState(false);

  const currentAyValue = activeAyInput ?? lookups.active_academic_year;
  const currentTermValue = activeTermInput ?? lookups.active_term;

  const handleSaveActivePeriod = async () => {
    setSavingPeriod(true);
    try {
      const res = await api.put<{ message?: string }>('/api/lookups/active-period', {
        academic_year: currentAyValue.trim(),
        term: currentTermValue,
      });
      await refreshLookups();
      setActiveAyInput(null);
      setActiveTermInput(null);
      toast.success(res.data?.message || 'Active period updated.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to update active period.'));
    } finally {
      setSavingPeriod(false);
    }
  };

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
        <button type="button" className="btn-icon btn-icon-danger" onClick={() => handleDeleteLookup(key, row.value)} title="Remove">
          <Trash2 size={15} />
        </button>
      ),
      button: true,
      width: '90px',
    }
  ];

  const schColumns = [
    { name: 'ID', selector: (row: ScholarshipTypeItem) => row.id, sortable: true, width: '70px' },
    { name: 'Scholarship Name', selector: (row: ScholarshipTypeItem) => row.name, sortable: true, grow: 2 },
    {
      name: 'Actions',
      cell: (row: ScholarshipTypeItem) => (
        <button type="button" className="btn-icon btn-icon-danger" onClick={() => handleDeleteScholarship(row.id, row.name)} title="Remove">
          <Trash2 size={15} />
        </button>
      ),
      button: true,
      width: '90px',
    }
  ];

  const handleUpdateUser = async (
    userId: string,
    arRole: string,
    paymentsRole: string,
    isActive: boolean,
    password?: string
  ) => {
    if (isActive && arRole === 'none' && paymentsRole === 'none') {
      toast.warning('Assign at least one app role (Finance A/R or Payments) or deactivate the account.');
      return;
    }
    try {
      await api.put(`/api/admin/users/${userId}`, {
        ar_role: arRole,
        payments_role: paymentsRole,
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
      toast.warning("Email and Password required");
      return;
    }
    if (newArRole === 'none' && newPaymentsRole === 'none') {
      toast.warning('Assign at least one app role (Finance A/R or Payments).');
      return;
    }
    try {
      await api.post('/api/admin/users', {
        username: newUsername,
        password: newPassword,
        ar_role: newArRole,
        payments_role: newPaymentsRole
      });
      setNewUsername('');
      setNewPassword('');
      setNewArRole('viewer');
      setNewPaymentsRole('viewer');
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
    <div className="page-container">
      <PageHeader
        title="System Administration"
        subtitle="Manage users, database health, system configs, and view audit logs."
      />

      <div className="tabs">
        <button type="button" className={`tab-btn ${activeTab === 'users' ? 'active' : ''}`} onClick={() => setActiveTab('users')}><Users size={15} /> Manage Users</button>
        <button type="button" className={`tab-btn ${activeTab === 'fixes' ? 'active' : ''}`} onClick={() => setActiveTab('fixes')}><Wrench size={15} /> Database Fixes</button>
        <button type="button" className={`tab-btn ${activeTab === 'settings' ? 'active' : ''}`} onClick={() => setActiveTab('settings')}><Settings size={15} /> System Settings</button>
        <button type="button" className={`tab-btn ${activeTab === 'audit' ? 'active' : ''}`} onClick={() => setActiveTab('audit')}><FileText size={15} /> Audit Logs</button>
      </div>

      {activeTab === 'users' && (
        <div className="stack-lg animate-fade-in">
          <div className="alert alert-info" role="status">
            <div className="alert-body">
              <Users size={15} />
              <span>
                Users and per-app roles (<strong>Finance A/R Role</strong> &amp; <strong>Payments Role</strong>) are shared with Student Payments Database. Set either side to <strong>No Access</strong> to restrict a user to a single app; changes apply across both systems immediately.
              </span>
            </div>
          </div>

          <div className="card stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><UserPlus size={17} /> Add New User</h3>
            </div>
            <div className="filter-bar">
              <div className="form-group">
                <label>Email</label>
                <input
                  type="email"
                  placeholder="name@nu.edu.eg"
                  value={newUsername}
                  onChange={e => setNewUsername(e.target.value)}
                />
              </div>
              <div className="form-group">
                <label>Password</label>
                <input
                  type="password"
                  placeholder="Min 8 characters"
                  value={newPassword}
                  onChange={e => setNewPassword(e.target.value)}
                />
              </div>
              <div className="form-group" style={{ maxWidth: '175px' }}>
                <label>Finance A/R Role</label>
                <select value={newArRole} onChange={e => setNewArRole(e.target.value)}>
                  <option value="none">No Access</option>
                  <option value="viewer">Viewer</option>
                  <option value="operator">Operator</option>
                  <option value="accountant">Accountant</option>
                  <option value="admin">Admin</option>
                </select>
              </div>
              <div className="form-group" style={{ maxWidth: '175px' }}>
                <label>Payments Role</label>
                <select value={newPaymentsRole} onChange={e => setNewPaymentsRole(e.target.value)}>
                  <option value="none">No Access</option>
                  <option value="viewer">Viewer</option>
                  <option value="operator">Operator</option>
                  <option value="accountant">Accountant</option>
                  <option value="admin">Admin</option>
                </select>
              </div>
              <button type="button" className="btn-primary" onClick={handleCreateUser}>Create User</button>
            </div>
          </div>

          <div className="stack-md">
            <h3 className="card-title">Existing Users</h3>
            <div className="adm-users-grid">
              {users.map(u => {
                const effAr = u.ar_role || (u.role === 'none' ? 'viewer' : u.role);
                const effPay = u.payments_role || (u.role === 'none' ? 'viewer' : u.role);
                const scopeBadge =
                  effAr === 'none' && effPay !== 'none'
                    ? 'Payments Only'
                    : effPay === 'none' && effAr !== 'none'
                    ? 'A/R Only'
                    : null;
                return (
                <div key={u.id} className="card stack-md">
                  <div className="row-between">
                    <div className="card-title">
                      <User size={17} className="text-primary" /> {u.email || u.username}
                    </div>
                    <div className="row-gap">
                      {u.is_primary_admin && (
                        <span className="badge badge-active">Primary Admin</span>
                      )}
                      {scopeBadge && (
                        <span className="badge badge-info">{scopeBadge}</span>
                      )}
                      <span className={`badge ${u.is_active ? 'badge-active' : 'badge-inactive'}`}>
                        {u.is_active ? 'Active' : 'Disabled'}
                      </span>
                    </div>
                  </div>

                  <div className="stack-sm">
                    <div className="adm-role-split">
                      <div className="form-group">
                        <label>Finance A/R Role</label>
                        <select
                          value={effAr}
                          disabled={Boolean(u.is_primary_admin)}
                          onChange={(e) => handleUpdateUser(u.id, e.target.value, effPay, u.is_active)}
                        >
                          <option value="none">No Access</option>
                          <option value="viewer">Viewer</option>
                          <option value="operator">Operator</option>
                          <option value="accountant">Accountant</option>
                          <option value="admin">Admin</option>
                        </select>
                      </div>

                      <div className="form-group">
                        <label>Payments Role</label>
                        <select
                          value={effPay}
                          disabled={Boolean(u.is_primary_admin)}
                          onChange={(e) => handleUpdateUser(u.id, effAr, e.target.value, u.is_active)}
                        >
                          <option value="none">No Access</option>
                          <option value="viewer">Viewer</option>
                          <option value="operator">Operator</option>
                          <option value="accountant">Accountant</option>
                          <option value="admin">Admin</option>
                        </select>
                      </div>
                    </div>

                    <label className="checkbox-label">
                      <input
                        type="checkbox"
                        checked={u.is_active}
                        disabled={Boolean(u.is_primary_admin)}
                        onChange={(e) => handleUpdateUser(u.id, effAr, effPay, e.target.checked)}
                      />
                      Account Active
                    </label>

                    <div className="form-group">
                      <label>Reset Password (leave blank to keep)</label>
                      <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                        <input
                          type="password"
                          placeholder="New Password"
                          id={`pwd-${u.id}`}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              const val = (e.target as HTMLInputElement).value;
                              if (val) handleUpdateUser(u.id, effAr, effPay, u.is_active, val);
                            }
                          }}
                        />
                        <button
                          type="button"
                          className="btn-secondary"
                          onClick={() => {
                            const val = (document.getElementById(`pwd-${u.id}`) as HTMLInputElement).value;
                            if (val) handleUpdateUser(u.id, effAr, effPay, u.is_active, val);
                          }}
                        >
                          Save
                        </button>
                      </div>
                    </div>
                  </div>
                </div>
                );
              })}
            </div>
          </div>
        </div>
      )}

      {activeTab === 'fixes' && (
        <div className="stack-md animate-fade-in">
          <div className="card stack-sm">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Users size={17} className="text-primary" /> Deduplicate Student Master (Sync to Fawry)</h3>
              <button
                type="button"
                className="btn-primary btn-sm"
                onClick={async () => {
                  const ok = await confirm({
                    title: 'Deduplicate Student Master?',
                    message: 'This will copy any Finance-A/R-only students into Student Payments Database student_master and remove duplicated name, email, phone, and college columns from the Finance A/R database.',
                    confirmLabel: 'Deduplicate Now',
                    variant: 'primary',
                  });
                  if (ok) void runFix('deduplicate-students');
                }}
              >
                Deduplicate Now
              </button>
            </div>
            <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
              Pushes any Finance-A/R-only student identities to Student Payments Database&apos;s <code>student_master</code> table, then clears duplicated identity columns locally so Student Payments Database remains the single source of truth.
            </p>
          </div>

          <div className="card stack-sm">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Sparkles size={17} className="text-primary" /> College Name Normalisation</h3>
              <button type="button" className="btn-primary btn-sm" onClick={() => runFix('college-names')}>Run Fix</button>
            </div>
            <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
              Strips whitespace and uppercases all college codes in the students table.
            </p>
          </div>

          <div className="card stack-sm">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Percent size={17} className="text-primary" /> Scholarship Percentage Normalisation</h3>
              <button type="button" className="btn-primary btn-sm" onClick={() => runFix('scholarships')}>Normalise Percentages</button>
            </div>
            <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
              Converts any percentage stored as a decimal (0.60 &rarr; 60.0) to 0&ndash;100 format.
            </p>
          </div>

          <div className="card stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Wrench size={17} className="text-primary" /> Bulk Update: Financial Dimensions (D365)</h3>
              <button type="button" className="btn-secondary btn-sm" onClick={handleDownloadTemplate}>
                <Download size={14} /> Download Verified Template
              </button>
            </div>
            <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
              Download the verified Excel template, fill your data, and upload it back to sync with the database.
            </p>

            <label htmlFor="dim-upload" className="dropzone">
              <input
                type="file"
                id="dim-upload"
                accept=".xlsx"
                className="dropzone-input"
                onChange={handleBulkDimensions}
              />
              <Upload size={22} />
              <span className="dropzone-title">Click to Browse Excel File (.xlsx)</span>
              <span className="dropzone-sub">Data will be processed and saved automatically</span>
            </label>
          </div>
        </div>
      )}

      {activeTab === 'settings' && settings && (
        <div className="stack-lg animate-fade-in">
          <section className="card stack-md">
            <div className="card-header" style={{ marginBottom: 0 }}>
              <h3 className="card-title"><Calendar size={17} className="text-primary" /> Active Academic Year &amp; Term</h3>
              <span className="badge badge-success">
                Current: {lookups.active_academic_year} &middot; {lookups.active_term} ({lookups.active_tx_year})
              </span>
            </div>
            <p className="text-muted" style={{ margin: 0, fontSize: '0.86rem' }}>
              Controls the default billing period and which yearly College + Level tuition price policy is applied during billing uploads.
            </p>
            <div className="filter-bar">
              <div className="form-group" style={{ maxWidth: '200px' }}>
                <label>Academic Year</label>
                <input
                  type="text"
                  placeholder="e.g. 2025/2026"
                  value={currentAyValue}
                  onChange={e => setActiveAyInput(e.target.value)}
                />
              </div>
              <div className="form-group" style={{ maxWidth: '180px' }}>
                <label>Active Term</label>
                <select value={currentTermValue} onChange={e => setActiveTermInput(e.target.value)}>
                  {(settings.VALID_TERMS || lookups.terms).map((t: string) => (
                    <option key={t} value={t}>{t}</option>
                  ))}
                </select>
              </div>
              <button type="button" className="btn-primary" onClick={handleSaveActivePeriod} disabled={savingPeriod}>
                {savingPeriod ? <span className="spinner-small" /> : 'Save Active Period'}
              </button>
            </div>
          </section>

          <div className="form-grid cols-2">
            <section className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Scholarship Types</h3>
              </div>
              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <input
                  type="text"
                  placeholder="New Scholarship Type (e.g. SCH: Excellence %)"
                  value={newScholarship}
                  onChange={e => setNewScholarship(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAddScholarship()}
                />
                <button type="button" className="btn-primary" onClick={handleAddScholarship}>
                  <Plus size={15} /> Add
                </button>
              </div>
              <div className="adm-dt-wrap">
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

            <section className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Scholarship Mappings</h3>
                <label htmlFor="mapping-upload" className="btn-secondary btn-sm">
                  <Upload size={14} /> Bulk Upload (.xlsx)
                </label>
                <input
                  type="file"
                  id="mapping-upload"
                  accept=".xlsx, .xls"
                  style={{ display: 'none' }}
                  onChange={handleUploadMappings}
                />
              </div>

              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <input
                  type="text"
                  placeholder="Charge Code (e.g. MeritHiScl)"
                  value={newMappingCode}
                  onChange={e => setNewMappingCode(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAddMapping()}
                />
                <select value={newMappingType} onChange={e => setNewMappingType(e.target.value)}>
                  <option value="">-- Category --</option>
                  {scholarshipTypes.map((st) => (
                    <option key={st.id} value={st.id}>{st.name}</option>
                  ))}
                </select>
                <button type="button" className="btn-primary" onClick={handleAddMapping}>
                  <Plus size={15} /> Add
                </button>
              </div>

              <div className="adm-dt-wrap">
                <DataTable
                  columns={[
                    { name: 'Charge Code', selector: (row: ScholarshipMappingItem) => row.charge_code, sortable: true },
                    { name: 'Scholarship Category', selector: (row: ScholarshipMappingItem) => row.scholarship_type_name, sortable: true },
                    {
                      name: 'Actions',
                      cell: (row: ScholarshipMappingItem) => (
                        <button
                          type="button"
                          onClick={() => handleDeleteMapping(row.id)}
                          className="btn-icon btn-icon-danger"
                          title="Delete Mapping"
                        >
                          <Trash2 size={15} />
                        </button>
                      ),
                      width: '90px',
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

          <div className="form-grid cols-3">
            <section className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Registered Colleges</h3>
              </div>
              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <input
                  type="text"
                  placeholder="New College (e.g. ENG)"
                  value={newCollege}
                  onChange={e => setNewCollege(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}
                />
                <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}>
                  <Plus size={15} /> Add
                </button>
              </div>
              <div className="adm-dt-wrap adm-dt-scroll">
                <DataTable
                  columns={createColumns('VALID_COLLEGES')}
                  data={(settings.VALID_COLLEGES || []).map((v: string) => ({ value: v }))}
                  customStyles={customStyles}
                  noHeader
                />
              </div>
            </section>

            <section className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Academic Terms</h3>
              </div>
              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <input
                  type="text"
                  placeholder="New Term (e.g. Winter)"
                  value={newTerm}
                  onChange={e => setNewTerm(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}
                />
                <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}>
                  <Plus size={15} /> Add
                </button>
              </div>
              <div className="adm-dt-wrap adm-dt-scroll">
                <DataTable
                  columns={createColumns('VALID_TERMS')}
                  data={(settings.VALID_TERMS || []).map((v: string) => ({ value: v }))}
                  customStyles={customStyles}
                  noHeader
                />
              </div>
            </section>

            <section className="card stack-md">
              <div className="card-header" style={{ marginBottom: 0 }}>
                <h3 className="card-title">Student Statuses</h3>
              </div>
              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <input
                  type="text"
                  placeholder="New Status (e.g. Graduated)"
                  value={newStatus}
                  onChange={e => setNewStatus(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}
                />
                <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}>
                  <Plus size={15} /> Add
                </button>
              </div>
              <div className="adm-dt-wrap adm-dt-scroll">
                <DataTable
                  columns={createColumns('VALID_STATUSES')}
                  data={(settings.VALID_STATUSES || []).map((v: string) => ({ value: v }))}
                  customStyles={customStyles}
                  noHeader
                />
              </div>
            </section>
          </div>
        </div>
      )}

      {activeTab === 'audit' && (
        <div className="stack-lg animate-fade-in">
          <div className="adm-audit-charts">
            <div className="card adm-chart-box">
              <div className="card-header" style={{ marginBottom: '12px' }}>
                <h4 className="card-title"><PieChartIcon size={16} className="text-primary" /> Logs Count by Action Type</h4>
              </div>
              <div style={{ flex: 1, minHeight: 0 }}>
                <ResponsiveContainer width="100%" height="100%">
                  <PieChart>
                    <Pie
                      data={actionChartData}
                      cx="50%"
                      cy="50%"
                      innerRadius={56}
                      outerRadius={92}
                      paddingAngle={4}
                      dataKey="value"
                    >
                      {actionChartData.map((_, index) => (
                        <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                      ))}
                    </Pie>
                    <Tooltip contentStyle={{ backgroundColor: 'var(--bg-elevated)', borderColor: 'var(--border-color)', color: 'var(--text-primary)', borderRadius: '8px', boxShadow: 'var(--shadow-modal)' }} />
                    <Legend verticalAlign="bottom" height={32} />
                  </PieChart>
                </ResponsiveContainer>
              </div>
            </div>

            <div className="card adm-chart-box">
              <div className="card-header" style={{ marginBottom: '12px' }}>
                <h4 className="card-title"><Activity size={16} className="text-primary" /> User Activity Volume</h4>
              </div>
              <div style={{ flex: 1, minHeight: 0 }}>
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={userChartData} layout="vertical" margin={{ top: 5, right: 24, left: 16, bottom: 5 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" />
                    <XAxis type="number" stroke="var(--text-secondary)" tick={{ fontSize: 12 }} />
                    <YAxis dataKey="name" type="category" stroke="var(--text-secondary)" width={84} tick={{ fontSize: 12 }} />
                    <Tooltip contentStyle={{ backgroundColor: 'var(--bg-elevated)', borderColor: 'var(--border-color)', color: 'var(--text-primary)', borderRadius: '8px', boxShadow: 'var(--shadow-modal)' }} />
                    <Bar dataKey="count" fill="#c2410c" radius={[0, 4, 4, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </div>
          </div>

          <div className="ledger-sheet">
            <div className="ledger-telemetry">
              <div className="telemetry-metrics">
                <div className="telemetry-metric">
                  <span className="telemetry-label">Audit Ledger</span>
                  <span className="telemetry-value">System Activity Trail</span>
                </div>
                <div className="telemetry-metric">
                  <span className="telemetry-label">Records Shown</span>
                  <span className="telemetry-value numeric">{logs.length}</span>
                </div>
              </div>
            </div>
            <div className="table-wrapper" style={{ maxHeight: '480px', overflowY: 'auto' }}>
              <table className="data-table">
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
                      <td className="numeric" style={{ whiteSpace: 'nowrap' }}>{new Date(l.time).toLocaleString()}</td>
                      <td>{l.user}</td>
                      <td><span className="badge badge-neutral">{l.action}</span></td>
                      <td>{l.target}</td>
                      <td>{l.detail}</td>
                    </tr>
                  ))}
                  {logs.length === 0 && <tr><td colSpan={5} style={{ textAlign: 'center', padding: '24px' }} className="text-muted">No audit logs found.</td></tr>}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
