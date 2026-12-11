export type WorkspaceId = 'pg' | 'ug';

export const WORKSPACE_STORAGE_KEY = 'nu-ar-workspace';
export const WORKSPACE_CHANGE_EVENT = 'ar-workspace-change';

export interface WorkspaceMeta {
  id: WorkspaceId;
  code: 'PG' | 'UG';
  name: string;
  shortLabel: string;
  badge: string;
  sidebarTag: string;
  themeLabel: string;
}

export const WORKSPACE_META: Record<WorkspaceId, WorkspaceMeta> = {
  pg: {
    id: 'pg',
    code: 'PG',
    name: 'Postgraduate',
    shortLabel: 'PG',
    badge: 'PG · Postgraduate',
    sidebarTag: 'PG · Postgraduate A/R',
    themeLabel: 'Warm Copper',
  },
  ug: {
    id: 'ug',
    code: 'UG',
    name: 'Undergraduate',
    shortLabel: 'UG',
    badge: 'UG · Undergraduate',
    sidebarTag: 'UG · Undergraduate A/R',
    themeLabel: 'Oxford Navy',
  },
};

export function normalizeWorkspace(raw?: string | null): WorkspaceId {
  return String(raw || '').trim().toLowerCase() === 'ug' ? 'ug' : 'pg';
}

export function getActiveWorkspace(): WorkspaceId {
  try {
    return normalizeWorkspace(localStorage.getItem(WORKSPACE_STORAGE_KEY));
  } catch {
    return 'pg';
  }
}

export function applyWorkspaceAttribute(workspace: WorkspaceId): void {
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.dataset.workspace = workspace;
  }
}

export function setActiveWorkspace(workspace: WorkspaceId): WorkspaceId {
  const next = normalizeWorkspace(workspace);
  try {
    localStorage.setItem(WORKSPACE_STORAGE_KEY, next);
  } catch {
    // ignore storage errors
  }
  applyWorkspaceAttribute(next);
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<WorkspaceId>(WORKSPACE_CHANGE_EVENT, { detail: next }));
  }
  return next;
}

export function resolveAllowedWorkspace(
  preferred: WorkspaceId,
  pgRole?: string | null,
  ugRole?: string | null
): WorkspaceId {
  const hasPg = String(pgRole || '').trim().toLowerCase() !== 'none';
  const hasUg = String(ugRole || '').trim().toLowerCase() !== 'none';
  if (preferred === 'ug' && hasUg) return 'ug';
  if (preferred === 'pg' && hasPg) return 'pg';
  if (hasPg) return 'pg';
  if (hasUg) return 'ug';
  return 'pg';
}

export function canAccessWorkspace(ws: WorkspaceId): boolean {
  try {
    const raw = localStorage.getItem(ws === 'ug' ? 'ug_role' : 'pg_role');
    if (!raw) return true;
    return raw.trim().toLowerCase() !== 'none';
  } catch {
    return true;
  }
}

// Apply immediately on module load to avoid any initial theme flash
applyWorkspaceAttribute(getActiveWorkspace());
