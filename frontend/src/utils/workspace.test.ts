import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { InternalAxiosRequestConfig } from 'axios';
import { api } from './api';
import {
  clearAuthStorage,
  getAvailableWorkspaces,
  getPgRole,
  getUgRole,
  getUserRole,
  isAdmin,
  storeSession,
} from './auth';
import {
  getActiveWorkspace,
  resolveAllowedWorkspace,
  setActiveWorkspace,
} from './workspace';

describe('PG/UG dual workspace state', () => {
  const realAdapter = api.defaults.adapter;

  beforeEach(() => {
    localStorage.clear();
    setActiveWorkspace('pg');
  });

  afterEach(() => {
    api.defaults.adapter = realAdapter;
    clearAuthStorage();
    localStorage.clear();
  });

  it('persists workspace, updates document attribute, and attaches X-AR-Workspace header', async () => {
    let seenHeader: string | undefined;
    api.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
      seenHeader = config.headers?.['X-AR-Workspace'] as string | undefined;
      return { data: { ok: true }, status: 200, statusText: 'OK', headers: {}, config };
    };

    setActiveWorkspace('ug');
    expect(getActiveWorkspace()).toBe('ug');
    expect(document.documentElement.dataset.workspace).toBe('ug');

    await api.get('/api/lookups');
    expect(seenHeader).toBe('ug');
  });

  it('lands UG-only users in UG and enforces workspace-specific permissions', () => {
    expect(resolveAllowedWorkspace('pg', 'none', 'admin')).toBe('ug');
    expect(resolveAllowedWorkspace('ug', 'viewer', 'none')).toBe('pg');

    storeSession({
      username: 'split@nu.edu.eg',
      user_role: 'admin',
      ar_role: 'admin',
      pg_role: 'viewer',
      ug_role: 'admin',
      payments_role: 'none',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    });

    expect(getPgRole()).toBe('viewer');
    expect(getUgRole()).toBe('admin');
    expect(getAvailableWorkspaces()).toEqual(['pg', 'ug']);

    setActiveWorkspace('pg');
    expect(getUserRole()).toBe('viewer');
    expect(isAdmin()).toBe(false);

    setActiveWorkspace('ug');
    expect(getUserRole()).toBe('admin');
    expect(isAdmin()).toBe(true);
  });

  it('automatically switches UG-only users to ug on storeSession', () => {
    setActiveWorkspace('pg');
    storeSession({
      username: 'ug_only@nu.edu.eg',
      user_role: 'operator',
      ar_role: 'operator',
      pg_role: 'none',
      ug_role: 'operator',
      payments_role: 'none',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    });
    expect(getActiveWorkspace()).toBe('ug');
    expect(getAvailableWorkspaces()).toEqual(['ug']);
    expect(getUserRole()).toBe('operator');
  });
});
