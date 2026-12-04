import { useState } from 'react';
import { NavLink, useNavigate } from 'react-router-dom';
import {
  LayoutDashboard,
  FileText,
  LogOut,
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
} from 'lucide-react';
import './Sidebar.css';
import { getUserRole } from '../utils/auth';

export default function Sidebar({
  isOpen,
  setIsOpen,
}: {
  isOpen?: boolean;
  setIsOpen?: (val: boolean) => void;
}) {
  const navigate = useNavigate();
  const username = localStorage.getItem('username') || 'User';
  const [role] = useState(() => getUserRole());
  const canWrite = role === 'Admin' || role === 'Editor';

  const handleLogout = () => {
    localStorage.removeItem('token');
    localStorage.removeItem('user_role');
    localStorage.removeItem('username');
    navigate('/login');
  };

  const closeOnMobile = () => {
    if (window.innerWidth <= 768 && setIsOpen) {
      setIsOpen(false);
    }
  };

  return (
    <>
      {isOpen && (
        <div
          className="sidebar-backdrop"
          onClick={() => setIsOpen && setIsOpen(false)}
        />
      )}
      <aside
        className={`sidebar ${!isOpen ? 'desktop-closed' : ''} ${
          isOpen ? 'mobile-open' : ''
        }`}
      >
        <div className="sidebar-header">
          <div className="sidebar-brand">
            <div className="brand-crest">NU</div>
            <div className="brand-copy">
              <span className="brand-org">Nile University</span>
              <span className="brand-product">Finance &amp; A/R</span>
            </div>
          </div>
          {setIsOpen && (
            <button
              type="button"
              className="mobile-close-btn"
              onClick={() => setIsOpen(false)}
              aria-label="Close navigation"
            >
              <X size={18} />
            </button>
          )}
        </div>

        <nav
          className="sidebar-nav"
          onClick={(e) => {
            if ((e.target as HTMLElement).closest('a')) closeOnMobile();
          }}
        >
          <div className="sidebar-title">Overview</div>

          <NavLink
            to="/dashboard"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <LayoutDashboard size={17} />
            <span>Dashboard</span>
          </NavLink>

          <NavLink
            to="/explorer"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <Search size={17} />
            <span>Student Explorer</span>
          </NavLink>

          <NavLink
            to="/statement"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <FileText size={17} />
            <span>Statement</span>
          </NavLink>

          <NavLink
            to="/reports"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <FileBarChart size={17} />
            <span>Reports</span>
          </NavLink>

          <div className="sidebar-title">Operations</div>

          {canWrite && (
            <NavLink
              to="/registration"
              className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
            >
              <UserPlus size={17} />
              <span>Registration</span>
            </NavLink>
          )}

          <NavLink
            to="/scholarships"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <Award size={17} />
            <span>Scholarships</span>
          </NavLink>

          <NavLink
            to="/policies"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <BookOpen size={17} />
            <span>Policies</span>
          </NavLink>

          {canWrite && (
            <NavLink
              to="/operations"
              className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
            >
              <Calculator size={17} />
              <span>Operations</span>
            </NavLink>
          )}

          {canWrite && (
            <NavLink
              to="/bulk"
              className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
            >
              <FileSpreadsheet size={17} />
              <span>Bulk Operations</span>
            </NavLink>
          )}

          <div className="sidebar-title">Integrations</div>

          <NavLink
            to="/d365"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <RefreshCw size={17} />
            <span>D365 Export</span>
          </NavLink>

          <NavLink
            to="/reconciliation"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <ArrowLeftRight size={17} />
            <span>Reconciliation</span>
          </NavLink>

          <div className="sidebar-title">Administration</div>

          <NavLink
            to="/batches"
            className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
          >
            <Archive size={17} />
            <span>Batch Management</span>
          </NavLink>

          {role === 'Admin' && (
            <NavLink
              to="/admin"
              className={({ isActive }) => `nav-item ${isActive ? 'active' : ''}`}
            >
              <ShieldCheck size={17} />
              <span>System Admin</span>
            </NavLink>
          )}
        </nav>

        <div className="sidebar-footer">
          <div className="user-profile">
            <div className="avatar">{username.charAt(0).toUpperCase()}</div>
            <div className="user-info">
              <p className="user-name">{username}</p>
              <p className="user-role">{role}</p>
            </div>
          </div>

          <button
            type="button"
            onClick={handleLogout}
            className="btn-logout-sidebar"
          >
            <LogOut size={15} />
            <span>Sign Out</span>
          </button>
        </div>
      </aside>
    </>
  );
}
