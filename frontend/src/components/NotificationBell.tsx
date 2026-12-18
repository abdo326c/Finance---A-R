import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { AlertOctagon, AlertTriangle, Bell, CheckCircle2, Info } from 'lucide-react';
import { api } from '../utils/api';
import { switchToFawryApp } from '../utils/sso';
import { hasPaymentsAccess } from '../utils/auth';
import { useToast } from '../context/useToast';
import { getApiErrorMessage } from '../utils/apiError';
import { timeAgo } from '../utils/timeAgo';
import './NotificationBell.css';

/**
 * Shared notification center: the same list Student Payments shows behind its bell.
 * Reading it here marks it read there too.
 */
export interface AppNotification {
  id: number;
  created_at: string;
  category: string;
  severity: 'info' | 'success' | 'warning' | 'error';
  title: string;
  body?: string | null;
  link_app?: 'ar' | 'payments' | null;
  link_path?: string | null;
  actor?: string | null;
  unread: boolean;
}

interface NotificationList {
  items: AppNotification[];
  unread_count: number;
  last_seen_id: number;
}

const PAGE = 20;
const POLL_MS = 120_000;

const CATEGORY_LABEL: Record<string, string> = {
  import: 'Import',
  period: 'Period lock',
  daily_check: 'Daily check',
  sync: 'Student sync',
  job: 'Scheduled job',
  dispute: 'Dispute',
  batch: 'A/R batch',
};

function SeverityIcon({ severity }: { severity: AppNotification['severity'] }) {
  if (severity === 'error') return <AlertOctagon size={16} />;
  if (severity === 'warning') return <AlertTriangle size={16} />;
  if (severity === 'success') return <CheckCircle2 size={16} />;
  return <Info size={16} />;
}

async function fetchNotifications(beforeId?: number): Promise<NotificationList> {
  const res = await api.get<NotificationList>('/api/notifications', {
    params: { limit: PAGE, ...(beforeId ? { before_id: beforeId } : {}) },
  });
  return res.data;
}

export default function NotificationBell() {
  const navigate = useNavigate();
  const { toast } = useToast();
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<AppNotification[]>([]);
  const [unread, setUnread] = useState(0);
  const [lastSeen, setLastSeen] = useState(0);
  const [failed, setFailed] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  const apply = useCallback((data: NotificationList, older: boolean) => {
    setItems((prev) => (older ? [...prev, ...data.items] : data.items));
    setUnread(data.unread_count || 0);
    setLastSeen(data.last_seen_id || 0);
    setHasMore(data.items.length >= PAGE);
    setFailed(false);
  }, []);

  const refresh = useCallback(
    () =>
      fetchNotifications()
        .then((data) => {
          apply(data, false);
          return data;
        })
        .catch(() => {
          setFailed(true);
          return null;
        }),
    [apply],
  );

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh();
    }, POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible') void refresh();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [refresh]);

  useEffect(() => {
    if (!open) return undefined;
    const onOutside = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    window.addEventListener('mousedown', onOutside);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('mousedown', onOutside);
      window.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const openPanel = async () => {
    setOpen(true);
    const data = await refresh();
    const newest = data?.items[0]?.id;
    if (data && newest && newest > (data.last_seen_id || 0)) {
      try {
        await api.post('/api/notifications/seen', { up_to_id: newest });
        setUnread(0);
        setLastSeen(newest);
      } catch {
        /* the badge stays until the next try */
      }
    }
  };

  const loadOlder = async () => {
    const oldest = items[items.length - 1]?.id;
    if (!oldest) return;
    try {
      apply(await fetchNotifications(oldest), true);
    } catch {
      toast.error('Older notifications could not be loaded.');
    }
  };

  const openItem = async (n: AppNotification) => {
    const path = String(n.link_path || '').trim();
    if (!path) return;
    setOpen(false);
    if (n.link_app === 'payments') {
      if (!hasPaymentsAccess()) {
        toast.error('You do not have access to Student Payments.');
        return;
      }
      try {
        await switchToFawryApp({ route: path });
      } catch (err: unknown) {
        toast.error(getApiErrorMessage(err, 'Unable to switch to Student Payments Database.'));
      }
      return;
    }
    navigate(path.startsWith('/') ? path : `/${path}`);
  };

  const label = unread ? `Notifications (${unread} new)` : 'Notifications';

  return (
    <div className="notif-wrap" ref={wrapRef}>
      <button
        type="button"
        className="action-icon-btn notif-bell"
        onClick={() => (open ? setOpen(false) : void openPanel())}
        title={label}
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
      >
        <Bell size={14} />
        {unread > 0 && (
          <span className="notif-badge" aria-hidden="true">
            {unread > 99 ? '99+' : unread}
          </span>
        )}
      </button>
      {open && (
        <div className="notif-panel" role="dialog" aria-label="Notifications">
          <div className="notif-panel-header">
            <strong>Notifications</strong>
            <span className="notif-panel-sub">Finance A/R &amp; Student Payments</span>
          </div>
          <div className="notif-list" aria-live="polite">
            {failed && items.length === 0 ? (
              <div className="notif-empty">Notifications could not be loaded. They will be tried again shortly.</div>
            ) : items.length === 0 ? (
              <div className="notif-empty">
                Nothing yet. Daily checks, imports, period locks, disputes and job failures will show here.
              </div>
            ) : (
              items.map((n) => {
                const meta = [CATEGORY_LABEL[n.category] || n.category, timeAgo(n.created_at), n.actor]
                  .filter(Boolean)
                  .join(' · ');
                const isUnread = n.id > lastSeen && n.unread;
                const content = (
                  <>
                    <span className="notif-icon">
                      <SeverityIcon severity={n.severity} />
                    </span>
                    <span className="notif-text">
                      <span className="notif-title">{n.title}</span>
                      {n.body && <span className="notif-body">{n.body}</span>}
                      <span className="notif-meta">
                        {meta}
                        {n.link_app === 'payments' && n.link_path ? ' · opens Student Payments' : ''}
                      </span>
                    </span>
                  </>
                );
                const cls = `notif-item is-${n.severity}${isUnread ? ' is-unread' : ''}`;
                return n.link_path ? (
                  <button key={n.id} type="button" className={cls} onClick={() => void openItem(n)}>
                    {content}
                  </button>
                ) : (
                  <div key={n.id} className={cls}>
                    {content}
                  </div>
                );
              })
            )}
          </div>
          {hasMore && (
            <div className="notif-panel-footer">
              <button type="button" className="btn-secondary btn-sm" onClick={() => void loadOlder()}>
                Show older
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
