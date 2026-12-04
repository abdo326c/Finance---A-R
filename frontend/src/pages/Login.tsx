import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  Calculator,
  CheckCircle2,
  Eye,
  EyeOff,
  FileSpreadsheet,
  Lock,
  ShieldCheck,
} from 'lucide-react';
import './Login.css';
import { API_BASE_URL } from '../utils/api';
import { useLookups } from '../context/useLookups';

export default function Login() {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [isChangingPw, setIsChangingPw] = useState(false);
  const [newPassword, setNewPassword] = useState('');
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [successMsg, setSuccessMsg] = useState('');
  const navigate = useNavigate();
  const { refreshLookups } = useLookups();

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccessMsg('');
    setLoading(true);

    if (isChangingPw) {
      try {
        const response = await fetch(`${API_BASE_URL}/api/auth/change-password`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            username,
            current_password: password,
            new_password: newPassword,
          }),
        });

        if (!response.ok) {
          const errData = await response.json();
          throw new Error(errData.detail || 'Failed to change password');
        }

        setSuccessMsg('Password updated successfully. You can now sign in.');
        setIsChangingPw(false);
        setPassword('');
        setNewPassword('');
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : 'Something went wrong');
      } finally {
        setLoading(false);
      }
      return;
    }

    try {
      const formData = new URLSearchParams();
      formData.append('username', username);
      formData.append('password', password);

      const response = await fetch(`${API_BASE_URL}/api/auth/token`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-www-form-urlencoded',
        },
        body: formData.toString(),
      });

      if (!response.ok) {
        throw new Error('Invalid username or password');
      }

      const data = await response.json();
      localStorage.setItem('token', data.access_token);
      localStorage.setItem('user_role', data.user_role);
      localStorage.setItem('username', data.username);
      void refreshLookups();

      navigate('/dashboard');
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Something went wrong');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-split">
      <section className="login-brand-panel">
        <div className="login-brand-grid" aria-hidden="true" />
        <div className="login-brand-content">
          <div className="login-brand-lockup">
            <div className="login-crest">NU</div>
            <div>
              <div className="login-brand-eyebrow">Nile University</div>
              <div className="login-brand-sub">Financial Affairs Division</div>
            </div>
          </div>

          <h1 className="login-hero-title">
            Student Accounts Receivable &amp; Tuition Ledger
          </h1>
          <p className="login-hero-desc">
            Centralized tuition billing, scholarship stacking controls, batch audit trails, and Microsoft Dynamics 365 reconciliation.
          </p>

          <div className="login-pillars">
            <div className="login-pillar">
              <div className="login-pillar-icon">
                <Calculator size={17} />
              </div>
              <div>
                <div className="login-pillar-title">Exact Ledger Integrity</div>
                <div className="login-pillar-sub">Real-time tuition billing, scholarship capping, and sibling discounts.</div>
              </div>
            </div>

            <div className="login-pillar">
              <div className="login-pillar-icon">
                <FileSpreadsheet size={17} />
              </div>
              <div>
                <div className="login-pillar-title">PowerCampus &amp; D365 Sync</div>
                <div className="login-pillar-sub">Automated reconciliation diagnostics and FTI journal exports.</div>
              </div>
            </div>

            <div className="login-pillar">
              <div className="login-pillar-icon">
                <ShieldCheck size={17} />
              </div>
              <div>
                <div className="login-pillar-title">Role-Based Governance</div>
                <div className="login-pillar-sub">Full audit history, reversible batches, and policy archives.</div>
              </div>
            </div>
          </div>
        </div>

        <div className="login-brand-footer">
          Nile University Finance Portal &middot; Authorized Personnel Only
        </div>
      </section>

      <section className="login-form-panel">
        <div className="login-card animate-fade-in">
          <div className="login-card-header">
            <div className="login-mobile-brand">
              <div className="login-crest login-crest-sm">NU</div>
              <span>Nile University Finance A/R</span>
            </div>
            <div className="login-card-badge">
              <Lock size={14} />
              <span>{isChangingPw ? 'Account Security' : 'Staff Sign In'}</span>
            </div>
            <h2>{isChangingPw ? 'Update Password' : 'Sign in to Finance A/R'}</h2>
            <p>
              {isChangingPw
                ? 'Verify your current password to set a new credential.'
                : 'Enter your university finance credentials to continue.'}
            </p>
          </div>

          {error && (
            <div className="login-alert login-alert-error animate-fade-in" role="alert">
              <AlertCircle size={16} />
              <span>{error}</span>
            </div>
          )}

          {successMsg && (
            <div className="login-alert login-alert-success animate-fade-in" role="status">
              <CheckCircle2 size={16} />
              <span>{successMsg}</span>
            </div>
          )}

          <form onSubmit={handleLogin} className="login-form">
            <div className="form-group">
              <label className="form-label" htmlFor="username">Username</label>
              <input
                id="username"
                type="text"
                placeholder="e.g. admin"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                required
                autoComplete="username"
              />
            </div>

            <div className="form-group">
              <label className="form-label" htmlFor="password">
                {isChangingPw ? 'Current Password' : 'Password'}
              </label>
              <div className="login-pw-wrap">
                <input
                  id="password"
                  type={showPassword ? 'text' : 'password'}
                  placeholder="Enter password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                  autoComplete="current-password"
                />
                <button
                  type="button"
                  className="login-pw-toggle"
                  onClick={() => setShowPassword((prev) => !prev)}
                  aria-label={showPassword ? 'Hide password' : 'Show password'}
                >
                  {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                </button>
              </div>
            </div>

            {isChangingPw && (
              <div className="form-group animate-fade-in">
                <label className="form-label" htmlFor="new-password">New Password</label>
                <div className="login-pw-wrap">
                  <input
                    id="new-password"
                    type={showNewPassword ? 'text' : 'password'}
                    placeholder="Enter new password"
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    required
                    autoComplete="new-password"
                  />
                  <button
                    type="button"
                    className="login-pw-toggle"
                    onClick={() => setShowNewPassword((prev) => !prev)}
                    aria-label={showNewPassword ? 'Hide new password' : 'Show new password'}
                  >
                    {showNewPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                </div>
              </div>
            )}

            <button
              type="submit"
              className="btn-primary login-btn"
              disabled={loading}
            >
              {loading
                ? 'Authenticating...'
                : isChangingPw
                  ? 'Save New Password'
                  : 'Sign In'}
            </button>

            <div className="login-switch-row">
              <button
                type="button"
                className="login-switch-btn"
                onClick={() => {
                  setIsChangingPw(!isChangingPw);
                  setError('');
                  setSuccessMsg('');
                  setPassword('');
                  setNewPassword('');
                }}
              >
                {isChangingPw ? 'Back to Sign In' : 'Change password'}
              </button>
            </div>
          </form>
        </div>
      </section>
    </div>
  );
}
