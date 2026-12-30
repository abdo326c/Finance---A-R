import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Award,
  Calculator,
  FileText,
  PanelLeft,
  Search,
  Sun,
  Moon,
  X,
  ArrowRight,
  ArrowUpRight,
  User,
  KeyRound,
  LogOut,
  Calendar,
  Inbox,
} from 'lucide-react';
import { useTheme } from '../context/useTheme';
import { useToast } from '../context/useToast';
import { useLookups } from '../context/useLookups';
import { COOKIE_SESSION_HEADERS, formatRoleLabel, getAvailableWorkspaces, getUserRole, hasPaymentsAccess, isAdmin as checkIsAdmin, isEditorOrAdmin, logoutSession, storeSession, type SessionResponse } from '../utils/auth';
import { canAccessWorkspace, getActiveWorkspace, setActiveWorkspace, WORKSPACE_CHANGE_EVENT, WORKSPACE_META, type WorkspaceId } from '../utils/workspace';
import { switchToFawryApp } from '../utils/sso';
import { api, cachedGet, clearApiCache } from '../utils/api';
import { getApiErrorMessage } from '../utils/apiError';
import './Topbar.css';
import NotificationBell from './NotificationBell';
import { currentAcademicYear } from '../utils/academicYear';

interface StudentResult {
  id: number;
  name: string;
  level?: string | null;
  college?: string | null;
  email: string;
  other_workspace?: WorkspaceId | null;
}

interface RouteMeta {
  path: string;
  title: string;
  section: string;
  writeOnly?: boolean;
  accountantOnly?: boolean;
  adminOnly?: boolean;
}

// Same groups and order as the sidebar, so the palette and the menu read alike.
const ROUTES: RouteMeta[] = [
  { path: '/dashboard', title: 'Dashboard', section: 'Overview' },
  { path: '/explorer', title: 'Student Explorer', section: 'Students' },
  { path: '/statement', title: 'Statement of Account', section: 'Students' },
  { path: '/registration', title: 'Student Registration', section: 'Students', writeOnly: true },
  { path: '/operations', title: 'Post Transaction', section: 'Billing & Aid', writeOnly: true },
  { path: '/bulk', title: 'Bulk Operations & Fawry Live Sync', section: 'Billing & Aid', writeOnly: true },
  { path: '/scholarships', title: 'Scholarships', section: 'Billing & Aid' },
  { path: '/sponsors', title: 'Sponsor Accounts', section: 'Billing & Aid' },
  { path: '/payment-plans', title: 'Payment Plans & PowerCampus Holds', section: 'Billing & Aid' },
  { path: '/reports', title: 'Reports', section: 'Reporting' },
  { path: '/reconciliation', title: 'Reconciliation', section: 'Reporting' },
  { path: '/d365', title: 'D365 Export', section: 'Reporting' },
  { path: '/policies', title: 'Tuition Policies', section: 'Administration' },
  { path: '/batches', title: 'Batch Management', section: 'Administration', accountantOnly: true },
  { path: '/admin', title: 'System Admin', section: 'Administration', adminOnly: true },
];

export default function Topbar({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const navigate = useNavigate();
  const { theme, toggleTheme } = useTheme();
  const { toast } = useToast();
  const { lookups, refreshLookups } = useLookups();
  const [workspace, setWorkspace] = useState<WorkspaceId>(() => getActiveWorkspace());
  const [role, setRole] = useState(() => getUserRole());
  const [availableWorkspaces, setAvailableWorkspaces] = useState<WorkspaceId[]>(() => getAvailableWorkspaces());
  const username = localStorage.getItem('username') || 'User';
  const canWrite = isEditorOrAdmin();
  const isAdmin = checkIsAdmin();

  useEffect(() => {
    const syncWorkspace = () => {
      setWorkspace(getActiveWorkspace());
      setRole(getUserRole());
      setAvailableWorkspaces(getAvailableWorkspaces());
    };
    window.addEventListener(WORKSPACE_CHANGE_EVENT, syncWorkspace);
    return () => window.removeEventListener(WORKSPACE_CHANGE_EVENT, syncWorkspace);
  }, []);

  const handleWorkspaceSwitch = (next: WorkspaceId) => {
    if (next === workspace) return;
    setActiveWorkspace(next);
    clearApiCache();
    void refreshLookups();
  };

  const [paletteOpen, setPaletteOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [students, setStudents] = useState<StudentResult[]>([]);
  const [searching, setSearching] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);

  const [switchingApp, setSwitchingApp] = useState(false);
  const [pwOpen, setPwOpen] = useState(false);
  const [curPw, setCurPw] = useState('');
  const [newPw, setNewPw] = useState('');
  const [confirmPw, setConfirmPw] = useState('');
  const [savingPw, setSavingPw] = useState(false);
  const pwRef = useRef<HTMLDivElement>(null);

  const [periodOpen, setPeriodOpen] = useState(false);
  const [periodYear, setPeriodYear] = useState('');
  const [periodTerm, setPeriodTerm] = useState('');
  const [savingPeriod, setSavingPeriod] = useState(false);
  const [inboxSummary, setInboxSummary] = useState<{ total: number; fawry: number; bm: number }>({
    total: 0,
    fawry: 0,
    bm: 0,
  });

  useEffect(() => {
    if (!canWrite) return;
    let active = true;
    const loadInbox = (force = false) => {
      if (force) clearApiCache();
      Promise.resolve(cachedGet<{ total_count?: number; fawry_count?: number; bm_count?: number }>('/api/fawry-sync/inbox-summary', undefined, 120_000))
        .then((data) => {
          if (!active || !data) return;
          setInboxSummary({
            total: Number(data.total_count || 0),
            fawry: Number(data.fawry_count || 0),
            bm: Number(data.bm_count || 0),
          });
        })
        .catch(() => {});
    };
    const onRefresh = () => loadInbox(true);
    loadInbox(false);
    window.addEventListener('ar-payments-inbox-refresh', onRefresh);
    return () => {
      active = false;
      window.removeEventListener('ar-payments-inbox-refresh', onRefresh);
    };
  }, [workspace, canWrite]);
  const visibleRoutes = useMemo(
    () =>
      ROUTES.filter((r) => {
        if (r.adminOnly && role !== 'admin') return false;
        if (r.accountantOnly && role !== 'admin' && role !== 'accountant') return false;
        if (r.writeOnly && !canWrite) return false;
        return true;
      }),
    [role, canWrite]
  );

  const filteredRoutes = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return visibleRoutes;
    return visibleRoutes.filter(
      (r) => r.title.toLowerCase().includes(q) || r.section.toLowerCase().includes(q)
    );
  }, [query, visibleRoutes]);

  const closePalette = () => {
    setPaletteOpen(false);
    setQuery('');
    setStudents([]);
    setActiveIndex(0);
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((prev) => {
          if (prev) {
            setQuery('');
            setStudents([]);
          }
          return !prev;
        });
      } else if (e.key === 'Escape') {
        closePalette();
        setPwOpen(false);
        setPeriodOpen(false);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  useEffect(() => {
    if (!pwOpen && !periodOpen) return;
    const onOutside = (e: MouseEvent) => {
      if (pwRef.current && !pwRef.current.contains(e.target as Node)) {
        setPwOpen(false);
        setPeriodOpen(false);
      }
    };
    window.addEventListener('mousedown', onOutside);
    return () => window.removeEventListener('mousedown', onOutside);
  }, [pwOpen, periodOpen]);

  useEffect(() => {
    if (paletteOpen) {
      const id = window.setTimeout(() => inputRef.current?.focus(), 40);
      return () => window.clearTimeout(id);
    }
  }, [paletteOpen]);

  useEffect(() => {
    if (!paletteOpen) return;
    const q = query.trim();
    if (q.length < 2) {
      return;
    }

    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setSearching(true);
      try {
        const res = await api.get<StudentResult[]>(
          `/api/lookups/students/search?q=${encodeURIComponent(q)}`,
          { signal: controller.signal }
        );
        setStudents(res.data.slice(0, 6));
        setActiveIndex(0);
      } catch (err) {
        if (!controller.signal.aborted) {
          console.error('Quick search failed', err);
          setStudents([]);
        }
      } finally {
        if (!controller.signal.aborted) {
          setSearching(false);
        }
      }
    }, 220);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [query, paletteOpen]);

  const go = (to: string) => {
    closePalette();
    navigate(to);
  };

  const goOtherModule = (targetWs: WorkspaceId, to: string) => {
    closePalette();
    setActiveWorkspace(targetWs);
    clearApiCache();
    void refreshLookups();
    navigate(to);
  };

  // Every row the arrow keys can land on, in display order: students first, then pages.
  // Enter runs a student's first action (or opens a page).
  const shownStudents = query.trim().length >= 2 && !searching ? students : [];
  const paletteItems = useMemo(() => {
    const items: Array<{ key: string; run: () => void }> = [];
    for (const s of shownStudents) {
      if (s.other_workspace) {
        if (canAccessWorkspace(s.other_workspace)) {
          const ws = s.other_workspace;
          items.push({ key: `s-${s.id}`, run: () => goOtherModule(ws, `/explorer?sid=${s.id}`) });
        }
      } else {
        items.push({ key: `s-${s.id}`, run: () => go(`/statement?sid=${s.id}`) });
      }
    }
    for (const r of filteredRoutes) {
      items.push({ key: `r-${r.path}`, run: () => go(r.path) });
    }
    return items;
    // go/goOtherModule only close the palette and navigate
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shownStudents, filteredRoutes]);

  const activeKey = paletteItems[Math.min(activeIndex, paletteItems.length - 1)]?.key;

  useEffect(() => {
    if (!activeKey) return;
    resultsRef.current
      ?.querySelector<HTMLElement>(`[data-cmd-key="${CSS.escape(activeKey)}"]`)
      ?.scrollIntoView({ block: 'nearest' });
  }, [activeKey]);

  const onPaletteKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (paletteItems.length === 0) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActiveIndex((i) => (i + 1) % paletteItems.length);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActiveIndex((i) => (i - 1 + paletteItems.length) % paletteItems.length);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      paletteItems[Math.min(activeIndex, paletteItems.length - 1)]?.run();
    }
  };

  const handleLogout = async () => {
    await logoutSession();
    navigate('/login');
  };

  const handlePasswordChange = async (e: React.FormEvent) => {
    e.preventDefault();
    if (newPw.length < 8) {
      toast.warning('New password must be at least 8 characters.');
      return;
    }
    if (newPw !== confirmPw) {
      toast.warning('Passwords do not match.');
      return;
    }
    setSavingPw(true);
    try {
      const res = await api.post<SessionResponse>('/api/auth/change-password', {
        username,
        current_password: curPw,
        new_password: newPw,
      }, { headers: COOKIE_SESSION_HEADERS });
      // The password change signs out every session, so keep this one on the new cookie
      if (res.data?.expires_at) {
        storeSession(res.data);
      }
      toast.success('Password updated. All other sessions have been signed out.');
      setCurPw('');
      setNewPw('');
      setConfirmPw('');
      setPwOpen(false);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to change password.'));
    } finally {
      setSavingPw(false);
    }
  };

  const togglePeriodPopover = () => {
    if (!isAdmin) return;
    if (!periodOpen) {
      setPeriodYear(lookups.active_academic_year || currentAcademicYear());
      setPeriodTerm(lookups.active_term || 'Spring');
      setPwOpen(false);
    }
    setPeriodOpen((prev) => !prev);
  };

  const handleSaveActivePeriod = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavingPeriod(true);
    try {
      const res = await api.put<{ message?: string }>('/api/lookups/active-period', {
        academic_year: periodYear.trim(),
        term: periodTerm,
      });
      await refreshLookups();
      toast.success(res.data?.message || 'Active period updated.');
      setPeriodOpen(false);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to update active academic period.'));
    } finally {
      setSavingPeriod(false);
    }
  };

  const computeMappedYearPreview = (ay: string, trm: string): string => {
    const m = ay.trim().replace('-', '/').match(/^(\d{4})\/(\d{4})$/);
    if (!m) return 'Invalid format (use YYYY/YYYY+1)';
    const s = Number(m[1]);
    const e = Number(m[2]);
    if (e !== s + 1) return 'End year must be start year + 1';
    const mapped = trm.trim().toLowerCase() === 'fall' ? s : e;
    return `Ledger year: ${trm} ${mapped}`;
  };

  return (
    <>
      <header className="workspace-topbar">
        <div className="topbar-left">
          <button
            type="button"
            className="sidebar-collapse-btn"
            onClick={onToggleSidebar}
            title="Collapse / Expand Sidebar"
            aria-label="Toggle Sidebar"
          >
            <PanelLeft size={15} />
          </button>

          {availableWorkspaces.length > 1 ? (
            <div className="workspace-switcher" role="tablist" aria-label="Academic module">
              {(['pg', 'ug'] as const).map((wsId) => {
                const meta = WORKSPACE_META[wsId];
                const active = workspace === wsId;
                return (
                  <button
                    key={wsId}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={`workspace-switch-btn ${active ? 'active' : ''}`}
                    onClick={() => handleWorkspaceSwitch(wsId)}
                    title={`Switch to ${meta.name} (${meta.code}) database`}
                  >
                    <span className={`workspace-dot workspace-dot-${wsId}`} aria-hidden="true" />
                    <span>{meta.code}</span>
                    <span className="workspace-switch-name">{meta.name}</span>
                  </button>
                );
              })}
            </div>
          ) : (
            <span className="workspace-badge-locked" title={`Assigned module: ${WORKSPACE_META[workspace].name}`}>
              <span className={`workspace-dot workspace-dot-${workspace}`} aria-hidden="true" />
              <span>{WORKSPACE_META[workspace].badge}</span>
            </span>
          )}

          <button
            type="button"
            className="topbar-search-trigger"
            onClick={() => setPaletteOpen(true)}
            title="Quick Search across Students & Views (Ctrl+K)"
          >
            <Search size={14} />
            <span className="topbar-search-placeholder">Search Student ID, Name or Page...</span>
            <span className="search-shortcut">Ctrl+K</span>
          </button>
        </div>

        <div className="topbar-right" ref={pwRef}>
          {canWrite && inboxSummary.total > 0 && (
            <button
              type="button"
              className="inbox-summary-pill"
              onClick={() => navigate(
                inboxSummary.fawry === 0 && inboxSummary.bm > 0
                  ? '/bulk?tab=fawry-sync&source=bm'
                  : '/bulk?tab=fawry-sync',
              )}
              title={`${inboxSummary.fawry} Fawry + ${inboxSummary.bm} BM unposted payments waiting in Live Sync`}
            >
              <Inbox size={13} />
              <span>{inboxSummary.total}<span className="inbox-summary-label"> Unposted</span></span>
            </button>
          )}

          {isAdmin ? (
            <button
              type="button"
              className="active-period-pill is-editable"
              onClick={togglePeriodPopover}
              title="Active Academic Year & Term (click to change)"
            >
              <Calendar size={13} />
              <span>{lookups.active_academic_year} &middot; {lookups.active_term}</span>
            </button>
          ) : (
            <span className="active-period-pill" title="Active Academic Year & Term">
              <Calendar size={13} />
              <span>{lookups.active_academic_year} &middot; {lookups.active_term}</span>
            </span>
          )}

          {isAdmin && periodOpen && (
            <div className="pw-popover active-period-popover animate-fade-in">
              <h4>Active Academic Year &amp; Term</h4>
              <form onSubmit={handleSaveActivePeriod} className="stack-sm">
                <div className="form-group">
                  <label htmlFor="tb-ay">Academic Year</label>
                  <input
                    id="tb-ay"
                    type="text"
                    placeholder={`e.g. ${currentAcademicYear()}`}
                    value={periodYear}
                    onChange={(e) => setPeriodYear(e.target.value)}
                    required
                  />
                </div>
                <div className="form-group">
                  <label htmlFor="tb-term">Active Term</label>
                  <select
                    id="tb-term"
                    value={periodTerm}
                    onChange={(e) => setPeriodTerm(e.target.value)}
                    required
                  >
                    {lookups.terms.map((t) => (
                      <option key={t} value={t}>{t}</option>
                    ))}
                  </select>
                </div>
                <small className="text-muted" style={{ fontSize: '0.74rem' }}>
                  {computeMappedYearPreview(periodYear, periodTerm)}
                </small>
                <div className="row-gap" style={{ justifyContent: 'flex-end', marginTop: '0.25rem' }}>
                  <button type="button" className="btn-secondary btn-sm" onClick={() => setPeriodOpen(false)}>
                    Cancel
                  </button>
                  <button type="submit" className="btn-primary btn-sm" disabled={savingPeriod}>
                    {savingPeriod ? 'Saving...' : 'Set Active'}
                  </button>
                </div>
              </form>
            </div>
          )}

          {hasPaymentsAccess() && (
            <button
              type="button"
              className="suite-switch-btn"
              disabled={switchingApp}
              onClick={async () => {
                setSwitchingApp(true);
                try {
                  await switchToFawryApp();
                } catch (err: unknown) {
                  toast.error(getApiErrorMessage(err, 'Unable to switch to Student Payments Database.'));
                  setSwitchingApp(false);
                }
              }}
              title="Switch seamlessly to Student Payments Database without logging in again"
              aria-label="Open Student Payments Database"
            >
              <span className="suite-switch-label">Student Payments Database</span>
              <ArrowUpRight size={13} />
            </button>
          )}

          <div className="user-profile-topbar">
            <div className="user-avatar-mini" title={username}>
              <User size={13} />
            </div>
            <span className="user-email-text" title={username}>{username}</span>
            <span className="role-pill">{formatRoleLabel(role)}</span>
            <span className="topbar-user-divider" aria-hidden="true" />
            <NotificationBell />
            <button
              type="button"
              className="action-icon-btn"
              onClick={() => setPwOpen((prev) => !prev)}
              title="Change My Password"
              aria-label="Change My Password"
            >
              <KeyRound size={14} />
            </button>
            <button
              type="button"
              className="action-icon-btn"
              onClick={toggleTheme}
              title={theme === 'dark' ? 'Switch to Warm Light Theme' : 'Switch to Studio Dark Theme'}
              aria-label="Toggle Theme"
            >
              {theme === 'dark' ? <Sun size={14} /> : <Moon size={14} />}
            </button>
            <button
              type="button"
              className="action-icon-btn text-danger"
              onClick={handleLogout}
              title="Sign Out"
              aria-label="Sign Out"
            >
              <LogOut size={14} />
            </button>
          </div>

          {pwOpen && (
            <div className="pw-popover animate-fade-in">
              <h4>Change My Password</h4>
              <form onSubmit={handlePasswordChange} className="stack-sm">
                <div className="form-group">
                  <label htmlFor="tb-cur-pw">Current Password</label>
                  <input
                    id="tb-cur-pw"
                    type="password"
                    value={curPw}
                    onChange={(e) => setCurPw(e.target.value)}
                    required
                    autoComplete="current-password"
                  />
                </div>
                <div className="form-group">
                  <label htmlFor="tb-new-pw">New Password</label>
                  <input
                    id="tb-new-pw"
                    type="password"
                    value={newPw}
                    onChange={(e) => setNewPw(e.target.value)}
                    minLength={8}
                    required
                    autoComplete="new-password"
                  />
                </div>
                <div className="form-group">
                  <label htmlFor="tb-conf-pw">Confirm New Password</label>
                  <input
                    id="tb-conf-pw"
                    type="password"
                    value={confirmPw}
                    onChange={(e) => setConfirmPw(e.target.value)}
                    minLength={8}
                    required
                    autoComplete="new-password"
                  />
                </div>
                <div className="row-gap" style={{ justifyContent: 'flex-end', marginTop: '0.25rem' }}>
                  <button type="button" className="btn-secondary btn-sm" onClick={() => setPwOpen(false)}>
                    Cancel
                  </button>
                  <button type="submit" className="btn-primary btn-sm" disabled={savingPw}>
                    {savingPw ? 'Saving...' : 'Update Password'}
                  </button>
                </div>
              </form>
            </div>
          )}
        </div>
      </header>

      {paletteOpen && (
        <div
          className="cmd-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget) closePalette();
          }}
        >
          <div className="cmd-modal" role="dialog" aria-modal="true" aria-label="Quick search">
            <div className="cmd-input-row">
              <Search size={16} className="cmd-search-icon" />
              <input
                ref={inputRef}
                type="text"
                className="cmd-input"
                placeholder="Type a student ID, name, email, or page..."
                value={query}
                onKeyDown={onPaletteKeyDown}
                role="combobox"
                aria-expanded="true"
                aria-controls="cmd-results"
                aria-activedescendant={activeKey ? `cmd-item-${activeKey}` : undefined}
                onChange={(e) => {
                  const val = e.target.value;
                  if (val.trim().length < 2) setStudents([]);
                  setQuery(val);
                  setActiveIndex(0);
                }}
              />
              {query && (
                <button
                  type="button"
                  className="btn-icon"
                  onClick={() => {
                    setQuery('');
                    setStudents([]);
                    inputRef.current?.focus();
                  }}
                  aria-label="Clear search"
                >
                  <X size={14} />
                </button>
              )}
              <button type="button" className="cmd-esc" onClick={closePalette}>
                ESC
              </button>
            </div>

            <div className="cmd-results" id="cmd-results" role="listbox" ref={resultsRef}>
              {query.trim().length >= 2 && (
                <div className="cmd-group">
                  <div className="cmd-group-label">
                    <span>Students</span>
                    {searching && <span className="cmd-searching">Searching...</span>}
                  </div>
                  {!searching && students.length === 0 ? (
                    <div className="cmd-empty">No matching students found for &ldquo;{query.trim()}&rdquo;</div>
                  ) : (
                    students.map((s) => (
                      <div
                        key={s.id}
                        id={`cmd-item-s-${s.id}`}
                        data-cmd-key={`s-${s.id}`}
                        role="option"
                        aria-selected={activeKey === `s-${s.id}`}
                        className={`cmd-student-row${activeKey === `s-${s.id}` ? ' is-active' : ''}`}
                      >
                        <div className="cmd-student-meta">
                          <span className="cmd-student-id">{s.id}</span>
                          <div>
                            <div className="cmd-student-name" style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
                              <span>{s.name}</span>
                              {s.level && (
                                <span className={`badge ${s.level === 'PG' ? 'badge-warning' : 'badge-info'}`}>{s.level}</span>
                              )}
                              {s.other_workspace && (
                                <span className="badge badge-warning">In {s.other_workspace.toUpperCase()} Module</span>
                              )}
                            </div>
                            <div className="cmd-student-email">{s.email}</div>
                          </div>
                        </div>
                        <div className="cmd-student-actions">
                          {s.other_workspace ? (
                            canAccessWorkspace(s.other_workspace) ? (
                              <button
                                type="button"
                                className="cmd-chip cmd-chip-primary"
                                onClick={() => goOtherModule(s.other_workspace!, `/explorer?sid=${s.id}`)}
                              >
                                <ArrowRight size={13} /> Switch to {s.other_workspace.toUpperCase()} &amp; Open
                              </button>
                            ) : (
                              <span className="text-muted" style={{ fontSize: '0.75rem' }}>
                                No {s.other_workspace.toUpperCase()} access
                              </span>
                            )
                          ) : (
                            <>
                              <button type="button" className="cmd-chip" onClick={() => go(`/statement?sid=${s.id}`)}>
                                <FileText size={13} /> Statement
                              </button>
                              <button type="button" className="cmd-chip" onClick={() => go(`/scholarships?sid=${s.id}`)}>
                                <Award size={13} /> Scholarships
                              </button>
                              {canWrite && (
                                <button type="button" className="cmd-chip cmd-chip-primary" onClick={() => go(`/operations?sid=${s.id}`)}>
                                  <Calculator size={13} /> Post Tx
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              )}

              <div className="cmd-group">
                <div className="cmd-group-label">
                  <span>{query.trim() ? 'Matching Pages' : 'Pages'}</span>
                </div>
                {filteredRoutes.length === 0 ? (
                  <div className="cmd-empty">No matching pages</div>
                ) : (
                  filteredRoutes.map((r) => (
                    <button
                      key={r.path}
                      id={`cmd-item-r-${r.path}`}
                      data-cmd-key={`r-${r.path}`}
                      type="button"
                      role="option"
                      aria-selected={activeKey === `r-${r.path}`}
                      className={`cmd-route-row${activeKey === `r-${r.path}` ? ' is-active' : ''}`}
                      onClick={() => go(r.path)}
                      onMouseEnter={() => {
                        const idx = paletteItems.findIndex((it) => it.key === `r-${r.path}`);
                        if (idx >= 0) setActiveIndex(idx);
                      }}
                    >
                      <span className="cmd-route-left">
                        <span className="cmd-route-section">{r.section}</span>
                        <span className="cmd-route-title">{r.title}</span>
                      </span>
                      <ArrowRight size={14} className="cmd-route-arrow" />
                    </button>
                  ))
                )}
              </div>
            </div>
            <div className="cmd-footer" aria-hidden="true">
              <span><kbd>↑</kbd><kbd>↓</kbd> move</span>
              <span><kbd>Enter</kbd> open (students: statement)</span>
              <span><kbd>Esc</kbd> close</span>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
