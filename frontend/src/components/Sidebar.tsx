import { NavLink } from 'react-router-dom';
import {
  LayoutDashboard,
  FileText,
  FileBarChart,
  Calculator,
  UserPlus,
  Award,
  ShieldCheck,
  RefreshCw,
  ArrowLeftRight,
  FileSpreadsheet,
  Archive,
  Search,
  X,
  BookOpen,
  Building2,
} from 'lucide-react';
import './Sidebar.css';
import { isAccountantOrAdmin, isAdmin, isEditorOrAdmin } from '../utils/auth';

export default function Sidebar({
  mobileOpen,
  setMobileOpen,
}: {
  mobileOpen: boolean;
  setMobileOpen: (val: boolean) => void;
}) {
  const canWrite = isEditorOrAdmin();
  const canViewBatches = isAccountantOrAdmin();
  const adminUser = isAdmin();

  const closeOnMobile = () => {
    if (window.innerWidth <= 768) {
      setMobileOpen(false);
    }
  };

  return (
    <>
      {mobileOpen && (
        <div
          className="sidebar-backdrop"
          onClick={() => setMobileOpen(false)}
        />
      )}
      <aside className={`sidebar ${mobileOpen ? 'mobile-open' : ''}`}>
        <button
          type="button"
          className="btn-icon sidebar-mobile-close"
          onClick={() => setMobileOpen(false)}
          aria-label="Close navigation"
        >
          <X size={18} />
        </button>

        <div className="app-brand">
          <div className="brand-badge">
            <img src="/brand-emblem.png" alt="Student Accounts" className="brand-icon" />
          </div>
          <div className="brand-info">
            <span className="brand-name">Student Accounts</span>
            <span className="brand-tag">TUITION DATABASE</span>
          </div>
        </div>

        <nav
          className="nav-menu"
          onClick={(e) => {
            if ((e.target as HTMLElement).closest('a')) closeOnMobile();
          }}
        >
          <div className="nav-section-label">Analytics</div>

          <NavLink
            to="/dashboard"
            title="Executive Dashboard"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <LayoutDashboard size={16} />
            <span className="nav-label-text">Dashboard</span>
          </NavLink>

          <NavLink
            to="/explorer"
            title="Student Explorer"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <Search size={16} />
            <span className="nav-label-text">Student Explorer</span>
          </NavLink>

          <NavLink
            to="/statement"
            title="Statement of Account"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <FileText size={16} />
            <span className="nav-label-text">Statement</span>
          </NavLink>

          <NavLink
            to="/reports"
            title="Management Reports"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <FileBarChart size={16} />
            <span className="nav-label-text">Reports</span>
          </NavLink>

          <div className="nav-section-label">Operations</div>

          {canWrite && (
            <NavLink
              to="/registration"
              title="Student Registration"
              className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
            >
              <UserPlus size={16} />
              <span className="nav-label-text">Registration</span>
            </NavLink>
          )}

          <NavLink
            to="/scholarships"
            title="Scholarships"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <Award size={16} />
            <span className="nav-label-text">Scholarships</span>
          </NavLink>

          <NavLink
            to="/sponsors"
            title="Sponsor Accounts"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <Building2 size={16} />
            <span className="nav-label-text">Sponsors</span>
          </NavLink>

          <NavLink
            to="/policies"
            title="Financial Policies"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <BookOpen size={16} />
            <span className="nav-label-text">Policies</span>
          </NavLink>

          {canWrite && (
            <NavLink
              to="/operations"
              title="Post Manual Transaction"
              className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
            >
              <Calculator size={16} />
              <span className="nav-label-text">Operations</span>
            </NavLink>
          )}

          {canWrite && (
            <NavLink
              to="/bulk"
              title="Bulk Operations & PowerCampus Sync"
              className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
            >
              <FileSpreadsheet size={16} />
              <span className="nav-label-text">Bulk Operations</span>
            </NavLink>
          )}

          <div className="nav-section-label">Integrations</div>

          <NavLink
            to="/d365"
            title="Dynamics 365 FTI Export"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <RefreshCw size={16} />
            <span className="nav-label-text">D365 Export</span>
          </NavLink>

          <NavLink
            to="/reconciliation"
            title="Account Reconciliation"
            className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
          >
            <ArrowLeftRight size={16} />
            <span className="nav-label-text">Reconciliation</span>
          </NavLink>

          {(canViewBatches || adminUser) && (
            <>
              <div className="nav-section-label">System</div>

              {canViewBatches && (
                <NavLink
                  to="/batches"
                  title="Batch Management"
                  className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
                >
                  <Archive size={16} />
                  <span className="nav-label-text">Batch Management</span>
                </NavLink>
              )}

              {adminUser && (
                <NavLink
                  to="/admin"
                  title="System Admin"
                  className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
                >
                  <ShieldCheck size={16} />
                  <span className="nav-label-text">System Admin</span>
                </NavLink>
              )}
            </>
          )}
        </nav>

        <div className="sidebar-footer-credit">
          <span>Finance Team &middot; Abdelrahman Mohamed</span>
        </div>
      </aside>
    </>
  );
}
