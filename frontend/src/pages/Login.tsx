import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  CheckCircle2,
  Code2,
  Eye,
  EyeOff,
  LogIn,
} from 'lucide-react';
import './Login.css';
import { API_BASE_URL } from '../utils/api';
import { normalizeAppRole, normalizeRole } from '../utils/auth';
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
          'X-AR-Client': '1',
        },
        body: formData.toString(),
      });

      if (!response.ok) {
        const errData = await response.json().catch(() => ({}));
        throw new Error(errData.detail || 'Invalid username or password');
      }

      const data = await response.json();
      localStorage.setItem('token', data.access_token);
      localStorage.setItem('user_role', normalizeRole(data.user_role));
      if (data.payments_role) {
        localStorage.setItem('payments_role', normalizeAppRole(data.payments_role));
      }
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
    <div className="auth-overlay">
      <div className="auth-grid-bg" aria-hidden="true" />
      <div className="auth-shell">
        <div className="auth-left-pane">
          <div className="auth-card">
            <h1 className="auth-headline">
              {isChangingPw ? 'Update password' : 'Sign in'}
            </h1>
            <p className="auth-subline">
              {isChangingPw
                ? 'Verify your current password to set a new credential.'
                : 'Enter your NU Finance credentials to continue.'}
            </p>

            {error && (
              <div className="alert alert-danger" role="alert">
                <div className="alert-body">
                  <AlertCircle size={15} />
                  <span>{error}</span>
                </div>
              </div>
            )}

            {successMsg && (
              <div className="alert alert-success" role="status">
                <div className="alert-body">
                  <CheckCircle2 size={15} />
                  <span>{successMsg}</span>
                </div>
              </div>
            )}

            <form onSubmit={handleLogin} className="auth-form">
              <div className="form-group">
                <label htmlFor="username">Email</label>
                <input
                  id="username"
                  type="email"
                  placeholder="e.g. name@nu.edu.eg"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  required
                  autoComplete="email"
                />
              </div>

              <div className="form-group">
                <label htmlFor="password">
                  {isChangingPw ? 'Current Password' : 'Password'}
                </label>
                <div className="password-input-wrap">
                  <input
                    id="password"
                    type={showPassword ? 'text' : 'password'}
                    placeholder="Enter your password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    required
                    autoComplete="current-password"
                  />
                  <button
                    type="button"
                    className="password-eye-btn"
                    onClick={() => setShowPassword((prev) => !prev)}
                    aria-label={showPassword ? 'Hide password' : 'Show password'}
                    title="Show/hide password"
                  >
                    {showPassword ? <EyeOff size={15} /> : <Eye size={15} />}
                  </button>
                </div>
              </div>

              {isChangingPw && (
                <div className="form-group animate-fade-in">
                  <label htmlFor="new-password">New Password</label>
                  <div className="password-input-wrap">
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
                      className="password-eye-btn"
                      onClick={() => setShowNewPassword((prev) => !prev)}
                      aria-label={showNewPassword ? 'Hide new password' : 'Show new password'}
                      title="Show/hide password"
                    >
                      {showNewPassword ? <EyeOff size={15} /> : <Eye size={15} />}
                    </button>
                  </div>
                </div>
              )}

              <button
                type="submit"
                className="btn-primary btn-lg btn-block"
                disabled={loading}
              >
                <LogIn size={16} />
                {loading
                  ? 'Authenticating...'
                  : isChangingPw
                    ? 'Save New Password'
                    : 'Sign In'}
              </button>

              <div className="auth-switch-row">
                <button
                  type="button"
                  className="auth-switch-btn"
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
        </div>

        <div className="auth-right-showcase" aria-hidden="true">
          <div>
            <span className="showcase-org-tag">Nile University · Accounts Receivable</span>
          </div>

          <div className="showcase-center">
            <h2 className="showcase-title">
              Student Accounts Receivable &amp; Tuition Database
            </h2>
            <div className="showcase-accent-rule" />
            <div className="showcase-dedication">
              <span className="dedication-kicker">Made for</span>
              <div className="dedication-team">NU Finance Team</div>
            </div>
            <div className="dedication-author-pill">
              <Code2 size={14} />
              <span>By <strong>Abdelrahman Mohamed</strong></span>
            </div>
          </div>

          <div className="showcase-bottom-marks">
            <span>PowerCampus</span>
            <span className="showcase-marks-dot">&middot;</span>
            <span>Dynamics 365</span>
            <span className="showcase-marks-dot">&middot;</span>
            <span>Tuition Ledger</span>
          </div>
        </div>
      </div>
    </div>
  );
}
