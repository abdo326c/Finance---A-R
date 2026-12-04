import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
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
  Lock,
} from 'lucide-react';
import { useTheme } from '../context/useTheme';
import { getUserRole } from '../utils/auth';
import { api } from '../utils/api';
import './Topbar.css';

interface StudentResult {
  id: number;
  name: string;
  email: string;
}

interface RouteMeta {
  path: string;
  title: string;
  section: string;
  writeOnly?: boolean;
  adminOnly?: boolean;
}

const ROUTES: RouteMeta[] = [
  { path: '/dashboard', title: 'Dashboard', section: 'Overview' },
  { path: '/explorer', title: 'Student Explorer', section: 'Overview' },
  { path: '/statement', title: 'Student Statement', section: 'Overview' },
  { path: '/reports', title: 'Reports', section: 'Overview' },
  { path: '/registration', title: 'Registration', section: 'Operations', writeOnly: true },
  { path: '/scholarships', title: 'Scholarships', section: 'Operations' },
  { path: '/policies', title: 'Policies', section: 'Operations' },
  { path: '/operations', title: 'Operations & Billing', section: 'Operations', writeOnly: true },
  { path: '/bulk', title: 'Bulk Operations', section: 'Operations', writeOnly: true },
  { path: '/d365', title: 'D365 Export', section: 'Integrations' },
  { path: '/reconciliation', title: 'Reconciliation', section: 'Integrations' },
  { path: '/batches', title: 'Batch Management', section: 'Administration' },
  { path: '/admin', title: 'System Admin', section: 'Administration', adminOnly: true },
];

export default function Topbar({
  sidebarOpen,
  onToggleSidebar,
}: {
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
}) {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const { theme, toggleTheme } = useTheme();
  const [role] = useState(() => getUserRole());
  const canWrite = role === 'Admin' || role === 'Editor';

  const [paletteOpen, setPaletteOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [students, setStudents] = useState<StudentResult[]>([]);
  const [searching, setSearching] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const currentMeta = useMemo(
    () => ROUTES.find((r) => pathname.startsWith(r.path)) || { path: pathname, title: 'Finance A/R', section: 'Overview' },
    [pathname]
  );

  const visibleRoutes = useMemo(
    () =>
      ROUTES.filter((r) => {
        if (r.adminOnly && role !== 'Admin') return false;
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
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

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

    const timer = window.setTimeout(async () => {
      setSearching(true);
      try {
        const res = await api.get<StudentResult[]>(
          `/api/lookups/students/search?q=${encodeURIComponent(q)}`
        );
        setStudents(res.data.slice(0, 6));
      } catch {
        setStudents([]);
      } finally {
        setSearching(false);
      }
    }, 220);

    return () => window.clearTimeout(timer);
  }, [query, paletteOpen]);

  const go = (to: string) => {
    closePalette();
    navigate(to);
  };

  return (
    <>
      <header className="app-topbar">
        <div className="topbar-left">
          <button
            type="button"
            className="btn-icon topbar-toggle"
            onClick={onToggleSidebar}
            title={sidebarOpen ? 'Hide sidebar' : 'Show sidebar'}
            aria-label={sidebarOpen ? 'Hide sidebar' : 'Show sidebar'}
          >
            <PanelLeft size={19} />
          </button>
          <div className="topbar-breadcrumb">
            <span className="topbar-section">{currentMeta.section}</span>
            <span className="topbar-sep">/</span>
            <h1 className="topbar-title">{currentMeta.title}</h1>
          </div>
        </div>

        <button
          type="button"
          className="topbar-search-trigger"
          onClick={() => setPaletteOpen(true)}
        >
          <Search size={15} />
          <span className="topbar-search-placeholder">Search students or pages...</span>
          <kbd className="topbar-kbd">Ctrl K</kbd>
        </button>

        <div className="topbar-right">
          {role === 'Viewer' && (
            <span className="topbar-role-pill topbar-role-readonly" title="Read-only permissions">
              <Lock size={12} />
              <span>Read-Only</span>
            </span>
          )}
          {role !== 'Viewer' && (
            <span className="topbar-role-pill">{role}</span>
          )}
          <button
            type="button"
            onClick={toggleTheme}
            className="topbar-theme-btn"
            title={theme === 'dark' ? 'Switch to Light Mode' : 'Switch to Dark Mode'}
          >
            {theme === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
            <span className="topbar-theme-label">{theme === 'dark' ? 'Light' : 'Dark'}</span>
          </button>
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
              <Search size={17} className="cmd-search-icon" />
              <input
                ref={inputRef}
                type="text"
                className="cmd-input"
                placeholder="Type a student ID, name, email, or page name..."
                value={query}
                onChange={(e) => {
                  const val = e.target.value;
                  if (val.trim().length < 2) setStudents([]);
                  setQuery(val);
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
                  <X size={15} />
                </button>
              )}
              <button
                type="button"
                className="cmd-esc"
                onClick={closePalette}
              >
                ESC
              </button>
            </div>

            <div className="cmd-results">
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
                      <div key={s.id} className="cmd-student-row">
                        <div className="cmd-student-meta">
                          <span className="cmd-student-id">{s.id}</span>
                          <div>
                            <div className="cmd-student-name">{s.name}</div>
                            <div className="cmd-student-email">{s.email}</div>
                          </div>
                        </div>
                        <div className="cmd-student-actions">
                          <button
                            type="button"
                            className="cmd-chip"
                            onClick={() => go(`/statement?sid=${s.id}`)}
                          >
                            <FileText size={13} />
                            Statement
                          </button>
                          <button
                            type="button"
                            className="cmd-chip"
                            onClick={() => go(`/scholarships?sid=${s.id}`)}
                          >
                            <Award size={13} />
                            Scholarships
                          </button>
                          {canWrite && (
                            <button
                              type="button"
                              className="cmd-chip cmd-chip-primary"
                              onClick={() => go(`/operations?sid=${s.id}`)}
                            >
                              <Calculator size={13} />
                              Post Tx
                            </button>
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
                      type="button"
                      className="cmd-route-row"
                      onClick={() => go(r.path)}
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
          </div>
        </div>
      )}
    </>
  );
}
