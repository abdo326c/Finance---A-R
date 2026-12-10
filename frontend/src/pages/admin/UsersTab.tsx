import { useState, useEffect, useCallback } from 'react';
import { Users, UserPlus, User } from 'lucide-react';
import { api } from '../../utils/api';
import { useToast } from '../../context/useToast';
import { getApiErrorMessage } from '../../utils/apiError';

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

/** Admin → Manage Users: create users and set their A/R and Payments roles. */
export default function UsersTab() {
  const { toast } = useToast();
  const [users, setUsers] = useState<SystemUserItem[]>([]);
  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newArRole, setNewArRole] = useState('viewer');
  const [newPaymentsRole, setNewPaymentsRole] = useState('viewer');

  const fetchUsers = useCallback(async () => {
    try {
      const res = await api.get<SystemUserItem[]>('/api/admin/users');
      setUsers(res.data);
    } catch (e) {
      console.error(e);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const load = async () => {
      if (!active) return;
      await fetchUsers();
    };
    void load();
    return () => { active = false; };
  }, [fetchUsers]);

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

  return (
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
  );
}
