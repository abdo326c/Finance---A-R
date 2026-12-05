import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  CheckCircle2,
  Code2,
  Eye,
  EyeOff,
  KeyRound,
  LogIn,
  Mail,
} from 'lucide-react';
import './Login.css';
import { API_BASE_URL } from '../utils/api';
import { normalizeAppRole, normalizeRole } from '../utils/auth';
import { useLookups } from '../context/useLookups';

type AuthMode = 'login' | 'change' | 'forgot' | 'reset';

function extractResetTokenFromHash(): string {
  try {
    const rawHash = window.location.hash || '';
    if (!rawHash) return '';
    const params = new URLSearchParams(rawHash.replace(/^#/, ''));
    return params.get('reset')?.trim() || '';
  } catch {
    return '';
  }
}

export default function Login() {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [resetToken, setResetToken] = useState(() => extractResetTokenFromHash());
  const [mode, setMode] = useState<AuthMode>(() =>
    extractResetTokenFromHash() ? 'reset' : 'login'
  );
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [successMsg, setSuccessMsg] = useState('');
  const navigate = useNavigate();
  const { refreshLookups } = useLookups();

  useEffect(() => {
    try {
      const rawHash = window.location.hash || '';
      if (!rawHash.includes('reset=')) return;
      const params = new URLSearchParams(rawHash.replace(/^#/, ''));
      if (params.has('reset')) {
        params.delete('reset');
        const rem = params.toString();
        const nextUrl = `${window.location.pathname}${window.location.search}${rem ? `#${rem}` : ''}`;
        window.history.replaceState(null, '', nextUrl);
      }
    } catch {
      // ignore history errors
    }
  }, []);

  const switchMode = (nextMode: AuthMode) => {
    setMode(nextMode);
    setError('');
    setSuccessMsg('');
    setPassword('');
    setNewPassword('');
    setConfirmPassword('');
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccessMsg('');

    if (mode === 'forgot') {
      setLoading(true);
      try {
        const response = await fetch(`${API_BASE_URL}/api/auth/forgot-password`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email: username.trim() }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(data.detail || 'Failed to request password reset');
        }
        setSuccessMsg(
          data.message ||
            'If an active account exists for that email, a password reset link has been sent. Please check your inbox.'
        );
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : 'Something went wrong');
      } finally {
        setLoading(false);
      }
      return;
    }

    if (mode === 'reset') {
      if (newPassword.length < 8) {
        setError('New password must be at least 8 characters.');
        return;
      }
      if (newPassword !== confirmPassword) {
        setError('Passwords do not match.');
        return;
      }
      setLoading(true);
      try {
        const response = await fetch(`${API_BASE_URL}/api/auth/reset-password`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            token: resetToken,
            new_password: newPassword,
          }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(data.detail || 'Failed to reset password');
        }
        setResetToken('');
        setNewPassword('');
        setConfirmPassword('');
        setMode('login');
        setSuccessMsg(
          data.message || 'Your password has been reset. You can now sign in with your new password.'
        );
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : 'Something went wrong');
      } finally {
        setLoading(false);
      }
      return;
    }

    setLoading(true);
    if (mode === 'change') {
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
        setMode('login');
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

  const headline =
    mode === 'forgot'
      ? 'Forgot password'
      : mode === 'reset'
        ? 'Set new password'
        : mode === 'change'
          ? 'Update password'
          : 'Sign in';

  const subline =
    mode === 'forgot'
      ? 'Enter your @nu.edu.eg email address to receive a one-time reset link.'
      : mode === 'reset'
        ? 'Choose a new password (at least 8 characters) for your NU Finance account.'
        : mode === 'change'
          ? 'Verify your current password to set a new credential.'
          : 'Enter your NU Finance credentials to continue.';

  return (
    <div className="auth-overlay">
      <div className="auth-grid-bg" aria-hidden="true" />
      <div className="auth-shell">
        <div className="auth-left-pane">
          <div className="auth-card">
            <h1 className="auth-headline">{headline}</h1>
            <p className="auth-subline">{subline}</p>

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

            <form onSubmit={handleSubmit} className="auth-form">
              {(mode === 'login' || mode === 'change' || mode === 'forgot') && (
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
              )}

              {(mode === 'login' || mode === 'change') && (
                <div className="form-group">
                  <label htmlFor="password">
                    {mode === 'change' ? 'Current Password' : 'Password'}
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
              )}

              {(mode === 'change' || mode === 'reset') && (
                <div className="form-group animate-fade-in">
                  <label htmlFor="new-password">New Password</label>
                  <div className="password-input-wrap">
                    <input
                      id="new-password"
                      type={showNewPassword ? 'text' : 'password'}
                      placeholder="Min 8 characters"
                      value={newPassword}
                      onChange={(e) => setNewPassword(e.target.value)}
                      required
                      minLength={8}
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

              {mode === 'reset' && (
                <div className="form-group animate-fade-in">
                  <label htmlFor="confirm-password">Confirm New Password</label>
                  <input
                    id="confirm-password"
                    type={showNewPassword ? 'text' : 'password'}
                    placeholder="Re-enter new password"
                    value={confirmPassword}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    required
                    minLength={8}
                    autoComplete="new-password"
                  />
                </div>
              )}

              <button
                type="submit"
                className="btn-primary btn-lg btn-block"
                disabled={loading}
              >
                {mode === 'forgot' ? <Mail size={16} /> : mode === 'reset' ? <KeyRound size={16} /> : <LogIn size={16} />}
                {loading
                  ? mode === 'forgot'
                    ? 'Sending link...'
                    : mode === 'reset'
                      ? 'Resetting...'
                      : 'Authenticating...'
                  : mode === 'forgot'
                    ? 'Send Reset Link'
                    : mode === 'reset'
                      ? 'Reset Password'
                      : mode === 'change'
                        ? 'Save New Password'
                        : 'Sign In'}
              </button>

              <div className="auth-switch-row" style={{ display: 'flex', justifyContent: mode === 'login' ? 'space-between' : 'center', gap: '1rem' }}>
                {mode === 'login' ? (
                  <>
                    <button
                      type="button"
                      className="auth-switch-btn"
                      onClick={() => switchMode('forgot')}
                    >
                      Forgot password?
                    </button>
                    <button
                      type="button"
                      className="auth-switch-btn"
                      onClick={() => switchMode('change')}
                    >
                      Change password
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="auth-switch-btn"
                    onClick={() => switchMode('login')}
                  >
                    Back to Sign In
                  </button>
                )}
              </div>
            </form>
          </div>
        </div>

        <div className="auth-right-showcase" aria-hidden="true">
          <div className="showcase-center">
            <div className="showcase-brand-lockup">
              <img
                src="/brand-emblem.png"
                alt="Student Accounts & Tuition Database"
                className="showcase-brand-emblem"
              />
              <div className="showcase-brand-text">
                <span className="showcase-brand-primary">STUDENT ACCOUNTS</span>
                <span className="showcase-brand-secondary">&amp; TUITION DATABASE</span>
              </div>
            </div>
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
