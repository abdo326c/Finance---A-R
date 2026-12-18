import React, { Suspense, lazy, useEffect, useRef, useState } from 'react';
import { BrowserRouter, Routes, Route, Navigate, useLocation } from 'react-router-dom';
import ErrorBoundary from './components/ErrorBoundary';
import Login from './pages/Login';
import Sidebar from './components/Sidebar';
import Topbar from './components/Topbar';
import { ThemeProvider } from './context/ThemeContext';
import { ToastProvider } from './context/ToastContext';
import { useToast } from './context/useToast';
import { LookupsProvider } from './context/LookupsContext';
import { api, clearApiCache } from './utils/api';
import { clearAuthStorage, getToken, isAccountantOrAdmin, isAdmin, isTokenExpired, isUgConfigured, logoutSession, storeSession, type SessionResponse } from './utils/auth';
import { applyWorkspaceAttribute, getActiveWorkspace, WORKSPACE_CHANGE_EVENT, type WorkspaceId } from './utils/workspace';
import { exchangeIncomingSsoTicket } from './utils/sso';

const Dashboard = lazy(() => import('./pages/Dashboard'));
const StudentStatement = lazy(() => import('./pages/StudentStatement'));
const Reports = lazy(() => import('./pages/Reports'));
const Operations = lazy(() => import('./pages/Operations'));
const Policies = lazy(() => import('./pages/Policies'));
const Scholarships = lazy(() => import('./pages/Scholarships'));
const Registration = lazy(() => import('./pages/Registration'));
const D365Export = lazy(() => import('./pages/D365Export'));
const Reconciliation = lazy(() => import('./pages/Reconciliation'));
const BulkOperations = lazy(() => import('./pages/BulkOperations'));
const BatchManagement = lazy(() => import('./pages/BatchManagement'));
const Sponsors = lazy(() => import('./pages/Sponsors'));
const PaymentPlans = lazy(() => import('./pages/PaymentPlans'));
const Admin = lazy(() => import('./pages/Admin'));
const StudentExplorer = lazy(() => import('./pages/StudentExplorer'));

const PageLoader = () => (
  <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', minHeight: '60vh', gap: '12px', color: 'var(--text-muted)', fontSize: '0.86rem' }}>
    <div className="spinner-large" />
    <span>Loading view...</span>
  </div>
);

const IDLE_TIMEOUT_MS = 30 * 60 * 1000;

const AppLayout = ({ children }: { children: React.ReactNode }) => {
  const { pathname } = useLocation();
  const [workspace, setWorkspace] = useState<WorkspaceId>(() => getActiveWorkspace());
  const [ugConfigured, setUgConfigured] = useState<boolean>(() => isUgConfigured());
  const [sidebarCollapsed, setSidebarCollapsed] = useState(
    () => localStorage.getItem('nu-ar-sidebar-collapsed') === 'true'
  );
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [, setAuthSyncTick] = useState(0);
  const lastActivityRef = useRef<number>(0);

  useEffect(() => {
    applyWorkspaceAttribute(workspace);
    const onWsChange = () => {
      setWorkspace(getActiveWorkspace());
      setUgConfigured(isUgConfigured());
      clearApiCache();
    };
    window.addEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
    return () => window.removeEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
  }, [workspace]);

  useEffect(() => {
    const handleResize = () => {
      if (window.innerWidth > 768) {
        setMobileMenuOpen(false);
      }
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  // Verify live session against backend on app mount (enforces token_version revocation)
  useEffect(() => {
    api
      .get<SessionResponse & { role?: string }>('/api/auth/me')
      .then((res) => {
        if (res.data?.username) {
          storeSession({
            ...res.data,
            user_role: res.data.ar_role || res.data.role || res.data.user_role || 'viewer',
          });
        }
        setWorkspace(getActiveWorkspace());
        setUgConfigured(isUgConfigured());
        setAuthSyncTick((t) => t + 1);
      })
      .catch(() => {
        // 401 interceptor handles clearing storage and redirecting to /login
      });
  }, []);

  // Enforce 30-minute inactivity timeout matching backend config
  useEffect(() => {
    lastActivityRef.current = Date.now();
    const markActive = () => {
      const now = Date.now();
      if (now - lastActivityRef.current > 30_000) {
        lastActivityRef.current = now;
      }
    };
    const events: Array<keyof WindowEventMap> = ['pointerdown', 'keydown', 'scroll'];
    events.forEach((ev) => window.addEventListener(ev, markActive, { passive: true }));

    const timer = window.setInterval(() => {
      if (Date.now() - lastActivityRef.current >= IDLE_TIMEOUT_MS) {
        void logoutSession().then(() => {
          window.location.href = '/login';
        });
      }
    }, 60_000);

    return () => {
      events.forEach((ev) => window.removeEventListener(ev, markActive));
      window.clearInterval(timer);
    };
  }, []);

  const handleToggleSidebar = () => {
    if (window.innerWidth <= 768) {
      setMobileMenuOpen((prev) => !prev);
    } else {
      setSidebarCollapsed((prev) => {
        const next = !prev;
        localStorage.setItem('nu-ar-sidebar-collapsed', String(next));
        return next;
      });
    }
  };

  return (
    <div className={`app-layout ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`}>
      <div className="workspace-accent-bar" aria-hidden="true" />
      <Sidebar
        mobileOpen={mobileMenuOpen}
        setMobileOpen={setMobileMenuOpen}
      />

      <div className="workspace-column">
        <Topbar onToggleSidebar={handleToggleSidebar} />
        <main className="main-content">
          {workspace === 'ug' && !ugConfigured && (
            <div style={{ maxWidth: '1520px', margin: '1rem auto 0', padding: '0 clamp(1.25rem, 2.5vw, 2.25rem)' }}>
              <div className="alert alert-warning" role="alert" style={{ marginBottom: 0 }}>
                <div className="alert-body">
                  <strong>Undergraduate (UG) database is not connected yet.</strong> Add <code>UG_TURSO_DATABASE_URL</code> and <code>UG_TURSO_AUTH_TOKEN</code> in Google Cloud Run environment variables to activate the UG ledger. PG data remains active and isolated in the PG workspace.
                </div>
              </div>
            </div>
          )}
          <ErrorBoundary key={workspace} resetKey={`${workspace}:${pathname}`}>
            <Suspense fallback={<PageLoader />}>{children}</Suspense>
          </ErrorBoundary>
        </main>
      </div>
    </div>
  );
};

const ProtectedRoute = ({
  children,
  minRole,
}: {
  children: React.ReactNode;
  minRole?: 'accountant' | 'admin';
}) => {
  const token = getToken();
  if (!token || isTokenExpired(token)) {
    clearAuthStorage();
    return <Navigate to="/login" replace />;
  }
  if (minRole === 'admin' && !isAdmin()) {
    return <Navigate to="/dashboard" replace />;
  }
  if (minRole === 'accountant' && !isAccountantOrAdmin()) {
    return <Navigate to="/dashboard" replace />;
  }
  return <AppLayout>{children}</AppLayout>;
};

/** Uses an incoming handoff ticket; asks first if it would switch to another account. */
function SsoHandoff({ onDone }: { onDone: () => void }) {
  const { confirm } = useToast();
  const started = useRef(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    void exchangeIncomingSsoTicket((current, incoming) =>
      confirm({
        title: 'Switch account?',
        message: `You are signed in as ${current}. This link would sign you in as ${incoming} instead.`,
        confirmLabel: `Switch to ${incoming}`,
        cancelLabel: `Stay as ${current}`,
        variant: 'primary',
      }),
    ).finally(onDone);
  }, [confirm, onDone]);
  return <PageLoader />;
}

function App() {
  const [ssoChecking, setSsoChecking] = useState(() =>
    typeof window !== 'undefined' && window.location.hash.includes('sso=')
  );

  if (ssoChecking) {
    return (
      <ThemeProvider>
        <ToastProvider>
          <SsoHandoff onDone={() => setSsoChecking(false)} />
        </ToastProvider>
      </ThemeProvider>
    );
  }

  return (
    <ThemeProvider>
      <ToastProvider>
        <LookupsProvider>
          <BrowserRouter>
            <Routes>
              <Route path="/login" element={<Login />} />
              <Route path="/" element={<Navigate to="/dashboard" replace />} />
              <Route path="/dashboard" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
              <Route path="/statement" element={<ProtectedRoute><StudentStatement /></ProtectedRoute>} />
              <Route path="/reports" element={<ProtectedRoute><Reports /></ProtectedRoute>} />
              <Route path="/operations" element={<ProtectedRoute><Operations /></ProtectedRoute>} />
              <Route path="/policies" element={<ProtectedRoute><Policies /></ProtectedRoute>} />
              <Route path="/scholarships" element={<ProtectedRoute><Scholarships /></ProtectedRoute>} />
              <Route path="/registration" element={<ProtectedRoute><Registration /></ProtectedRoute>} />
              <Route path="/d365" element={<ProtectedRoute><D365Export /></ProtectedRoute>} />
              <Route path="/reconciliation" element={<ProtectedRoute><Reconciliation /></ProtectedRoute>} />
              <Route path="/bulk" element={<ProtectedRoute><BulkOperations /></ProtectedRoute>} />
              <Route path="/batches" element={<ProtectedRoute minRole="accountant"><BatchManagement /></ProtectedRoute>} />
              <Route path="/sponsors" element={<ProtectedRoute><Sponsors /></ProtectedRoute>} />
              <Route path="/payment-plans" element={<ProtectedRoute><PaymentPlans /></ProtectedRoute>} />
              <Route path="/admin" element={<ProtectedRoute minRole="admin"><Admin /></ProtectedRoute>} />
              <Route path="/explorer" element={<ProtectedRoute><StudentExplorer /></ProtectedRoute>} />
              <Route path="*" element={<Navigate to="/dashboard" replace />} />
            </Routes>
          </BrowserRouter>
        </LookupsProvider>
      </ToastProvider>
    </ThemeProvider>
  );
}

export default App;
