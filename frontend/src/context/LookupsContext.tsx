import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { cachedGet, clearApiCache } from '../utils/api';
import { getToken, isTokenExpired } from '../utils/auth';
import { EMPTY_LOOKUPS, LookupsContext, type SystemLookups } from './useLookups';

export function LookupsProvider({ children }: { children: React.ReactNode }) {
  const [lookups, setLookups] = useState<SystemLookups>(EMPTY_LOOKUPS);
  const [loading, setLoading] = useState(false);

  const refreshLookups = useCallback(async () => {
    const token = getToken();
    if (!token || isTokenExpired(token)) return;
    clearApiCache();
    setLoading(true);
    try {
      const data = await cachedGet<SystemLookups>('/api/lookups', undefined, 60_000);
      setLookups({
        years: data.years || [],
        colleges: data.colleges || [],
        terms: data.terms?.length ? data.terms : EMPTY_LOOKUPS.terms,
        statuses: data.statuses?.length ? data.statuses : EMPTY_LOOKUPS.statuses,
        scholarships: data.scholarships || {},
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
        const data = await cachedGet<SystemLookups>('/api/lookups', undefined, 60_000);
        if (!active) return;
        setLookups({
          years: data.years || [],
          colleges: data.colleges || [],
          terms: data.terms?.length ? data.terms : EMPTY_LOOKUPS.terms,
          statuses: data.statuses?.length ? data.statuses : EMPTY_LOOKUPS.statuses,
          scholarships: data.scholarships || {},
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
