import React, { Suspense, lazy, useEffect, useRef, useState } from 'react';
import { BrowserRouter, Routes, Route, Navigate, useLocation } from 'react-router-dom';
import ErrorBoundary from './components/ErrorBoundary';
import Login from './pages/Login';
import Sidebar from './components/Sidebar';
import Topbar from './components/Topbar';
import { ThemeProvider } from './context/ThemeContext';
import { ToastProvider } from './context/ToastContext';
import { LookupsProvider } from './context/LookupsContext';
import { api } from './utils/api';
import { clearAuthStorage, getToken, isAccountantOrAdmin, isAdmin, isTokenExpired, logoutSession, normalizeAppRole, normalizeRole } from './utils/auth';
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
  const [sidebarCollapsed, setSidebarCollapsed] = useState(
    () => localStorage.getItem('nu-ar-sidebar-collapsed') === 'true'
  );
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [, setAuthSyncTick] = useState(0);
  const lastActivityRef = useRef<number>(0);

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
      .get<{ username: string; role: string; ar_role?: string; payments_role?: string }>('/api/auth/me')
      .then((res) => {
        if (res.data?.role || res.data?.ar_role) {
          localStorage.setItem('user_role', normalizeRole(res.data.ar_role || res.data.role));
        }
        if (res.data?.payments_role) {
          localStorage.setItem('payments_role', normalizeAppRole(res.data.payments_role));
        }
        if (res.data?.username) localStorage.setItem('username', res.data.username);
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
      <Sidebar
        mobileOpen={mobileMenuOpen}
        setMobileOpen={setMobileMenuOpen}
      />

      <div className="workspace-column">
        <Topbar onToggleSidebar={handleToggleSidebar} />
        <main className="main-content">
          <ErrorBoundary resetKey={pathname}>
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

function App() {
  const [ssoChecking, setSsoChecking] = useState(() =>
    typeof window !== 'undefined' && window.location.hash.includes('sso=')
  );

  useEffect(() => {
    if (!ssoChecking) return;
    void exchangeIncomingSsoTicket().finally(() => {
      setSsoChecking(false);
    });
  }, [ssoChecking]);

  if (ssoChecking) {
    return (
      <ThemeProvider>
        <PageLoader />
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
