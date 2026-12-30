import { useEffect, useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import type { LucideIcon } from 'lucide-react';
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
  CalendarClock,
  ChevronDown,
} from 'lucide-react';
import './Sidebar.css';
import { cachedGet, clearApiCache } from '../utils/api';
import { isAccountantOrAdmin, isAdmin, isEditorOrAdmin } from '../utils/auth';
import { getActiveWorkspace, WORKSPACE_CHANGE_EVENT, WORKSPACE_META, type WorkspaceId } from '../utils/workspace';

interface NavItem {
  to: string;
  label: string;
  title: string;
  icon: LucideIcon;
  visible?: boolean;
}

interface NavGroup {
  id: string;
  label: string;
  items: NavItem[];
}

const COLLAPSED_GROUPS_KEY = 'nu-ar-sidebar-closed-groups';

function readClosedGroups(): Set<string> {
  try {
    const raw = JSON.parse(localStorage.getItem(COLLAPSED_GROUPS_KEY) || '[]');
    return new Set(Array.isArray(raw) ? raw.map(String) : []);
  } catch {
    return new Set();
  }
}

export default function Sidebar({
  mobileOpen,
  setMobileOpen,
}: {
  mobileOpen: boolean;
  setMobileOpen: (val: boolean) => void;
}) {
  const [workspace, setWorkspace] = useState<WorkspaceId>(() => getActiveWorkspace());
  const [alarmCounts, setAlarmCounts] = useState<{ apply: number; remove: number }>({ apply: 0, remove: 0 });
  const [inboxCount, setInboxCount] = useState<number>(0);
  useEffect(() => {
    const onWsChange = () => setWorkspace(getActiveWorkspace());
    window.addEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
    return () => window.removeEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
  }, []);
  useEffect(() => {
    let active = true;
    const loadAlarms = (force = false) => {
      if (force) clearApiCache();
      Promise.resolve(cachedGet<{ apply_hold_count?: number; remove_hold_count?: number }>('/api/payment-plans/alarms/summary', undefined, 120_000))
        .then((data) => {
          if (!active || !data) return;
          setAlarmCounts({
            apply: Number(data.apply_hold_count || 0),
            remove: Number(data.remove_hold_count || 0),
          });
        })
        .catch(() => {});
    };
    const onRefresh = () => loadAlarms(true);
    loadAlarms(false);
    window.addEventListener('ar-payment-plan-alarms-refresh', onRefresh);
    return () => {
      active = false;
      window.removeEventListener('ar-payment-plan-alarms-refresh', onRefresh);
    };
  }, [workspace]);
  const canWrite = isEditorOrAdmin();
  const canViewBatches = isAccountantOrAdmin();
  const adminUser = isAdmin();
  useEffect(() => {
    if (!canWrite) return;
    let active = true;
    const loadInbox = (force = false) => {
      if (force) clearApiCache();
      Promise.resolve(cachedGet<{ total_count?: number }>('/api/fawry-sync/inbox-summary', undefined, 120_000))
        .then((data) => {
          if (!active || !data) return;
          setInboxCount(Number(data.total_count || 0));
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
  const { pathname } = useLocation();
  const [closedGroups, setClosedGroups] = useState<Set<string>>(readClosedGroups);

  // Grouped by what people do: look up students, bill them, report, administer.
  const groups: NavGroup[] = [
    {
      id: 'students',
      label: 'Students',
      items: [
        { to: '/explorer', label: 'Student Explorer', title: 'Student Explorer', icon: Search },
        { to: '/statement', label: 'Statement', title: 'Statement of Account', icon: FileText },
        { to: '/registration', label: 'Registration', title: 'Student Registration', icon: UserPlus, visible: canWrite },
      ],
    },
    {
      id: 'billing',
      label: 'Billing & Aid',
      items: [
        { to: '/operations', label: 'Post Transaction', title: 'Post Manual Transaction', icon: Calculator, visible: canWrite },
        { to: '/bulk', label: 'Bulk Operations', title: 'Bulk Operations, Fawry Live Sync & PowerCampus Sync', icon: FileSpreadsheet, visible: canWrite },
        { to: '/scholarships', label: 'Scholarships', title: 'Scholarships', icon: Award },
        { to: '/sponsors', label: 'Sponsors', title: 'Sponsor Accounts', icon: Building2 },
        { to: '/payment-plans', label: 'Payment Plans', title: 'Semester Payment Plans & PowerCampus Holds', icon: CalendarClock },
      ],
    },
    {
      id: 'reporting',
      label: 'Reporting',
      items: [
        { to: '/reports', label: 'Reports', title: 'Management Reports', icon: FileBarChart },
        { to: '/reconciliation', label: 'Reconciliation', title: 'Account Reconciliation', icon: ArrowLeftRight },
        { to: '/d365', label: 'D365 Export', title: 'Dynamics 365 FTI Export', icon: RefreshCw },
      ],
    },
    {
      id: 'admin',
      label: 'Administration',
      items: [
        { to: '/policies', label: 'Tuition Policies', title: 'Financial Policies', icon: BookOpen },
        { to: '/batches', label: 'Batch Management', title: 'Batch Management', icon: Archive, visible: canViewBatches },
        { to: '/admin', label: 'System Admin', title: 'System Admin', icon: ShieldCheck, visible: adminUser },
      ],
    },
  ];

  const closeOnMobile = () => {
    if (window.innerWidth <= 768) {
      setMobileOpen(false);
    }
  };

  const toggleGroup = (id: string) => {
    setClosedGroups(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      localStorage.setItem(COLLAPSED_GROUPS_KEY, JSON.stringify([...next]));
      return next;
    });
  };

  const renderLink = (item: NavItem) => {
    const Icon = item.icon;
    return (
      <NavLink
        key={item.to}
        to={item.to}
        title={item.title}
        className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}
      >
        <Icon size={16} />
        <span className="nav-label-text">{item.label}</span>
        {item.to === '/bulk' && canWrite && inboxCount > 0 && (
          <span
            className="nav-alarm-badge is-warning"
            title={`${inboxCount} unposted Fawry / BM payment(s) ready in Live Sync`}
          >
            {inboxCount}
          </span>
        )}
        {item.to === '/payment-plans' && (alarmCounts.apply > 0 || alarmCounts.remove > 0) && (
          <span
            className={`nav-alarm-badge ${alarmCounts.apply > 0 ? 'is-danger' : 'is-success'}`}
            title={`PowerCampus Alarms: +${alarmCounts.apply} Apply Hold, -${alarmCounts.remove} Remove Hold`}
          >
            {alarmCounts.apply + alarmCounts.remove}
          </span>
        )}
      </NavLink>
    );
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
            <span className="brand-tag">{WORKSPACE_META[workspace].sidebarTag}</span>
          </div>
        </div>

        <nav
          className="nav-menu"
          onClick={(e) => {
            if ((e.target as HTMLElement).closest('a')) closeOnMobile();
          }}
        >
          {renderLink({ to: '/dashboard', label: 'Dashboard', title: 'Executive Dashboard', icon: LayoutDashboard })}

          {groups.map(group => {
            const items = group.items.filter(item => item.visible !== false);
            if (items.length === 0) return null;
            // The group holding the current page always stays open.
            const holdsActive = items.some(item => pathname.startsWith(item.to));
            const open = holdsActive || !closedGroups.has(group.id);
            return (
              <div key={group.id} className={`nav-group ${open ? 'is-open' : ''}`}>
                <button
                  type="button"
                  className="nav-group-header"
                  onClick={() => toggleGroup(group.id)}
                  aria-expanded={open}
                  disabled={holdsActive}
                  title={holdsActive ? undefined : open ? `Collapse ${group.label}` : `Expand ${group.label}`}
                >
                  <span className="nav-section-label">{group.label}</span>
                  {!holdsActive && <ChevronDown size={13} className="nav-group-chevron" />}
                </button>
                <div className="nav-group-items">{items.map(renderLink)}</div>
              </div>
            );
          })}
        </nav>

        <div className="sidebar-footer-credit">
          <span>Finance Team &middot; Abdelrahman Mohamed</span>
        </div>
      </aside>
    </>
  );
}
