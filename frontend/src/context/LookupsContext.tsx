import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../utils/api';
import { getToken, isTokenExpired } from '../utils/auth';
import { EMPTY_LOOKUPS, LookupsContext, type SystemLookups } from './useLookups';

export function LookupsProvider({ children }: { children: React.ReactNode }) {
  const [lookups, setLookups] = useState<SystemLookups>(EMPTY_LOOKUPS);
  const [loading, setLoading] = useState(false);

  const refreshLookups = useCallback(async () => {
    const token = getToken();
    if (!token || isTokenExpired(token)) return;
    setLoading(true);
    try {
      const res = await api.get<SystemLookups>('/api/lookups');
      setLookups({
        years: res.data.years || [],
        colleges: res.data.colleges || [],
        terms: res.data.terms?.length ? res.data.terms : EMPTY_LOOKUPS.terms,
        statuses: res.data.statuses?.length ? res.data.statuses : EMPTY_LOOKUPS.statuses,
        scholarships: res.data.scholarships || {},
      });
    } catch (err) {
      console.error('Failed to fetch lookups', err);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const token = getToken();
    if (!token || isTokenExpired(token)) return;
    let active = true;
    const load = async () => {
      try {
        const res = await api.get<SystemLookups>('/api/lookups');
        if (!active) return;
        setLookups({
          years: res.data.years || [],
          colleges: res.data.colleges || [],
          terms: res.data.terms?.length ? res.data.terms : EMPTY_LOOKUPS.terms,
          statuses: res.data.statuses?.length ? res.data.statuses : EMPTY_LOOKUPS.statuses,
          scholarships: res.data.scholarships || {},
        });
      } catch (err) {
        console.error('Failed to fetch initial lookups', err);
      }
    };
    void load();
    return () => {
      active = false;
    };
  }, []);

  const value = useMemo(
    () => ({ lookups, loading, refreshLookups }),
    [lookups, loading, refreshLookups]
  );

  return <LookupsContext.Provider value={value}>{children}</LookupsContext.Provider>;
}
