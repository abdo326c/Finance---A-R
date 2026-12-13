import { useState } from 'react';
import { Users, Wrench, Settings, FileText, RefreshCw } from 'lucide-react';
import './Admin.css';
import PageHeader from '../components/PageHeader';
import UsersTab from './admin/UsersTab';
import FixesTab from './admin/FixesTab';
import SettingsTab from './admin/SettingsTab';
import AuditTab from './admin/AuditTab';
import StudentSyncTab from './admin/StudentSyncTab';

/** System administration. Each tab loads its own data when it is opened. */
export default function Admin() {
  const [activeTab, setActiveTab] = useState('users');

  return (
    <div className="page-container">
      <PageHeader
        title="System Administration"
        subtitle="Manage users, database health, system configs, and view audit logs."
      />

      <div className="tabs">
        <button type="button" className={`tab-btn ${activeTab === 'users' ? 'active' : ''}`} onClick={() => setActiveTab('users')}><Users size={15} /> Manage Users</button>
        <button type="button" className={`tab-btn ${activeTab === 'fixes' ? 'active' : ''}`} onClick={() => setActiveTab('fixes')}><Wrench size={15} /> Database Fixes</button>
        <button type="button" className={`tab-btn ${activeTab === 'student-sync' ? 'active' : ''}`} onClick={() => setActiveTab('student-sync')}><RefreshCw size={15} /> Student Data Sync</button>
        <button type="button" className={`tab-btn ${activeTab === 'settings' ? 'active' : ''}`} onClick={() => setActiveTab('settings')}><Settings size={15} /> System Settings</button>
        <button type="button" className={`tab-btn ${activeTab === 'audit' ? 'active' : ''}`} onClick={() => setActiveTab('audit')}><FileText size={15} /> Audit Logs</button>
      </div>

      {activeTab === 'users' && <UsersTab />}
      {activeTab === 'fixes' && <FixesTab />}
      {activeTab === 'student-sync' && <StudentSyncTab />}
      {activeTab === 'settings' && <SettingsTab />}
      {activeTab === 'audit' && <AuditTab />}
    </div>
  );
}
