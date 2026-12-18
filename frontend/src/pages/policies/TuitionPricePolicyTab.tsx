import { useState, useEffect, useCallback } from 'react';
import { Copy, RefreshCw, Plus, Save, CheckCircle } from 'lucide-react';
import { api, BULK_TIMEOUT_MS } from '../../utils/api';
import { getActiveWorkspace } from '../../utils/workspace';
import { useToast } from '../../context/useToast';
import { getApiErrorMessage } from '../../utils/apiError';
import { currentAcademicYear } from '../../utils/academicYear';

interface PricingRow {
  id: number;
  academic_year: string;
  college: string;
  level: string;
  cohort: string;
  price_per_hr: number | null;
  price_per_hr_usd: number | null;
  remedial_price_per_hr: number | null;
  remedial_price_per_hr_usd: number | null;
  notes: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

interface PricingResponse {
  academic_year: string;
  active_academic_year: string;
  active_term: string;
  active_tx_year: number;
  colleges: string[];
  levels: string[];
  cohorts: string[];
  policies: PricingRow[];
}

interface RecalcResult {
  message: string;
  batch_id: string | null;
  students_scanned: number;
  recalculated_count: number;
  scholarship_adjustments_count: number;
  skipped_missing_rate: number;
}

interface DraftUgRate {
  egp: string;
  usd: string;
  notes: string;
  updatedAt: string | null;
  updatedBy: string | null;
}

interface DraftPgRate {
  egp: string;
  remEgp: string;
  usd: string;
  remUsd: string;
  notes: string;
  updatedAt: string | null;
  updatedBy: string | null;
}

function emptyUgDraft(): DraftUgRate {
  return { egp: '', usd: '', notes: '', updatedAt: null, updatedBy: null };
}

function emptyPgDraft(): DraftPgRate {
  return { egp: '', remEgp: '', usd: '', remUsd: '', notes: '', updatedAt: null, updatedBy: null };
}

function formatCohortLabel(cohort: string): string {
  if (cohort === 'ALL') return 'Default (All)';
  if (cohort.startsWith('<')) return `Before ${cohort.slice(1)}`;
  return `Cohort ${cohort}`;
}

/** Tuition price policies: per-hour rates by year, college, level and cohort, and recalculation. */
export default function TuitionPricePolicyTab({
  activeAcademicYear,
  activeTerm,
  activeTxYear,
  usdToEgp,
  onUsdRateSaved,
  isAdmin,
}: {
  activeAcademicYear: string;
  activeTerm: string;
  activeTxYear: number;
  usdToEgp: number;
  onUsdRateSaved: () => Promise<void>;
  isAdmin: boolean;
}) {
  const { toast, confirm } = useToast();
  const workspace = getActiveWorkspace();
  const isUgWorkspace = workspace === 'ug';
  const [pricingYears, setPricingYears] = useState<string[]>([]);
  const [selectedAy, setSelectedAy] = useState<string>(activeAcademicYear || currentAcademicYear());
  const [currencyTab, setCurrencyTab] = useState<'EGP' | 'USD'>('EGP');
  const [usdRateDraft, setUsdRateDraft] = useState<string | null>(null);
  const [savingUsdRate, setSavingUsdRate] = useState(false);
  const usdRateInput = usdRateDraft ?? String(usdToEgp || 50);
  const [newYearInput, setNewYearInput] = useState('');
  const [colleges, setColleges] = useState<string[]>([]);
  const [cohorts, setCohorts] = useState<string[]>([]);
  const [selectedCohort, setSelectedCohort] = useState<string>('');
  const [ugDrafts, setUgDrafts] = useState<Record<string, Record<string, DraftUgRate>>>({});
  const [pgDrafts, setPgDrafts] = useState<Record<string, DraftPgRate>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [copySourceYear, setCopySourceYear] = useState('');
  const [copyPct, setCopyPct] = useState('0');
  const [copyOverwrite, setCopyOverwrite] = useState(false);
  const [copying, setCopying] = useState(false);

  const [recalculating, setRecalculating] = useState(false);
  const [recalcResult, setRecalcResult] = useState<RecalcResult | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  const applyPricingData = useCallback((data: PricingResponse) => {
    const cohortList = data.cohorts?.length ? data.cohorts : ['ALL'];
    setColleges(data.colleges);
    setCohorts(cohortList);
    setSelectedCohort((prev) => (prev && cohortList.includes(prev) ? prev : cohortList[0]));

    const nextUg: Record<string, Record<string, DraftUgRate>> = {};
    for (const coh of cohortList) {
      nextUg[coh] = {};
      for (const col of data.colleges) {
        nextUg[coh][col] = emptyUgDraft();
      }
    }

    const nextPg: Record<string, DraftPgRate> = {};
    for (const col of data.colleges) {
      nextPg[col] = emptyPgDraft();
    }

    for (const p of data.policies) {
      if (p.level === 'UG') {
        const cohKey = p.cohort || 'ALL';
        if (!nextUg[cohKey]) {
          nextUg[cohKey] = {};
          for (const col of data.colleges) nextUg[cohKey][col] = emptyUgDraft();
        }
        nextUg[cohKey][p.college] = {
          egp: p.price_per_hr != null && p.price_per_hr > 0 ? String(p.price_per_hr) : '',
          usd: p.price_per_hr_usd != null && p.price_per_hr_usd > 0 ? String(p.price_per_hr_usd) : '',
          notes: p.notes || '',
          updatedAt: p.updated_at,
          updatedBy: p.updated_by,
        };
      }
      if (p.level === 'PG') {
        const prevPg = nextPg[p.college] || emptyPgDraft();
        if (p.cohort === 'ALL' || !prevPg.updatedAt) {
          nextPg[p.college] = {
            egp: p.price_per_hr != null && p.price_per_hr > 0 ? String(p.price_per_hr) : '',
            remEgp: p.remedial_price_per_hr != null && p.remedial_price_per_hr > 0 ? String(p.remedial_price_per_hr) : '',
            usd: p.price_per_hr_usd != null && p.price_per_hr_usd > 0 ? String(p.price_per_hr_usd) : '',
            remUsd: p.remedial_price_per_hr_usd != null && p.remedial_price_per_hr_usd > 0 ? String(p.remedial_price_per_hr_usd) : '',
            notes: p.notes || '',
            updatedAt: p.updated_at,
            updatedBy: p.updated_by,
          };
        }
      }
    }

    setUgDrafts(nextUg);
    setPgDrafts(nextPg);
  }, []);

  useEffect(() => {
    let active = true;
    const fetchYears = async () => {
      try {
        const res = await api.get<string[]>('/api/policies/pricing/years');
        if (active) setPricingYears(res.data);
      } catch (err) {
        console.error(err);
      }
    };
    void fetchYears();
    return () => { active = false; };
  }, [reloadTick]);

  useEffect(() => {
    if (!selectedAy) return;
    let active = true;
    const fetchPricing = async () => {
      try {
        const res = await api.get<PricingResponse>('/api/policies/pricing', {
          params: { academic_year: selectedAy },
        });
        if (active) applyPricingData(res.data);
      } catch (err: unknown) {
        if (active) toast.error(getApiErrorMessage(err, 'Failed to load tuition price policy.'));
      } finally {
        if (active) setLoading(false);
      }
    };
    void fetchPricing();
    return () => { active = false; };
  }, [selectedAy, reloadTick, applyPricingData, toast]);

  const handleAddYear = () => {
    const cleaned = newYearInput.trim().replace('-', '/');
    const match = cleaned.match(/^(\d{4})\/(\d{4})$/);
    if (!match || Number(match[2]) !== Number(match[1]) + 1) {
      toast.warning(`Enter Academic Year as YYYY/YYYY+1 (e.g. ${currentAcademicYear()}).`);
      return;
    }
    if (!pricingYears.includes(cleaned)) {
      setPricingYears((prev) => [cleaned, ...prev].sort().reverse());
    }
    setLoading(true);
    setSelectedAy(cleaned);
    setNewYearInput('');
  };

  const activeCohort = selectedCohort || cohorts[0] || 'ALL';

  const updateUgDraft = (cohort: string, college: string, field: 'egp' | 'usd' | 'notes', value: string) => {
    setUgDrafts((prev) => ({
      ...prev,
      [cohort]: {
        ...(prev[cohort] || {}),
        [college]: {
          ...((prev[cohort] && prev[cohort][college]) || emptyUgDraft()),
          [field]: value,
        },
      },
    }));
  };

  const updatePgDraft = (college: string, field: 'egp' | 'remEgp' | 'usd' | 'remUsd' | 'notes', value: string) => {
    setPgDrafts((prev) => ({
      ...prev,
      [college]: {
        ...(prev[college] || emptyPgDraft()),
        [field]: value,
      },
    }));
  };

  const parseRateField = (raw: string, label: string): number | null | 'invalid' => {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const val = Number(trimmed);
    if (isNaN(val) || val < 0) {
      toast.warning(`Invalid ${label}.`);
      return 'invalid';
    }
    return val;
  };

  const handleSavePolicy = async () => {
    const items: Array<{
      college: string;
      level: string;
      cohort: string;
      price_per_hr: number | null;
      price_per_hr_usd: number | null;
      remedial_price_per_hr: number | null;
      remedial_price_per_hr_usd: number | null;
      notes: string | null;
    }> = [];

    if (isUgWorkspace) {
      for (const coh of cohorts) {
        const colMap = ugDrafts[coh] || {};
        for (const col of colleges) {
          const u = colMap[col];
          if (!u) continue;
          const ugEgp = parseRateField(u.egp, `UG (${formatCohortLabel(coh)}) EGP rate for ${col}`);
          const ugUsd = parseRateField(u.usd, `UG (${formatCohortLabel(coh)}) USD rate for ${col}`);
          if (ugEgp === 'invalid' || ugUsd === 'invalid') return;
          if (ugEgp !== null || ugUsd !== null) {
            items.push({
              college: col,
              level: 'UG',
              cohort: coh,
              price_per_hr: ugEgp,
              price_per_hr_usd: ugUsd,
              remedial_price_per_hr: null,
              remedial_price_per_hr_usd: null,
              notes: u.notes.trim() || null,
            });
          }
        }
      }
    } else {
      for (const col of colleges) {
        const p = pgDrafts[col];
        if (!p) continue;
        const pgEgp = parseRateField(p.egp, `PG EGP rate for ${col}`);
        const pgRemEgp = parseRateField(p.remEgp, `PG Remedial EGP rate for ${col}`);
        const pgUsd = parseRateField(p.usd, `PG USD rate for ${col}`);
        const pgRemUsd = parseRateField(p.remUsd, `PG Remedial USD rate for ${col}`);
        if (pgEgp === 'invalid' || pgRemEgp === 'invalid' || pgUsd === 'invalid' || pgRemUsd === 'invalid') {
          return;
        }
        if (pgEgp !== null || pgUsd !== null || pgRemEgp !== null || pgRemUsd !== null) {
          items.push({
            college: col,
            level: 'PG',
            cohort: 'ALL',
            price_per_hr: pgEgp,
            price_per_hr_usd: pgUsd,
            remedial_price_per_hr: pgRemEgp,
            remedial_price_per_hr_usd: pgRemUsd,
            notes: p.notes.trim() || null,
          });
        }
      }
    }

    if (items.length === 0) {
      toast.warning('Enter at least one rate before saving.');
      return;
    }

    setSaving(true);
    try {
      const res = await api.put<{ message: string }>('/api/policies/pricing', {
        academic_year: selectedAy,
        items,
      });
      toast.success(res.data.message);
      setLoading(true);
      setReloadTick((t) => t + 1);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to save price policy.'));
    } finally {
      setSaving(false);
    }
  };

  const handleCopyFromYear = async () => {
    if (!copySourceYear) {
      toast.warning('Select a source year to copy from.');
      return;
    }
    setCopying(true);
    try {
      const res = await api.post<{ message: string }>('/api/policies/pricing/copy', {
        source_year: copySourceYear,
        target_year: selectedAy,
        percent_change: Number(copyPct) || 0,
        overwrite: copyOverwrite,
      });
      toast.success(res.data.message);
      setLoading(true);
      setReloadTick((t) => t + 1);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to copy policy rates.'));
    } finally {
      setCopying(false);
    }
  };

  const handleSaveUsdRate = async () => {
    const val = Number(usdRateInput);
    if (isNaN(val) || val <= 0) {
      toast.warning('Enter a valid USD to EGP exchange rate greater than 0.');
      return;
    }
    setSavingUsdRate(true);
    try {
      const res = await api.put<{ message: string; usd_to_egp: number }>('/api/lookups/usd-rate', {
        usd_to_egp: val,
      });
      toast.success(res.data.message);
      setUsdRateDraft(null);
      await onUsdRateSaved();
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to save USD exchange rate.'));
    } finally {
      setSavingUsdRate(false);
    }
  };

  const handleRecalculateTerm = async () => {
    const ok = await confirm({
      title: `Recalculate ${activeTerm} ${activeTxYear}?`,
      message: `This will compare every billed student in ${activeTerm} ${activeTxYear} (${activeAcademicYear}) against the saved College + Level price policy, post tuition adjustments where rates changed, and automatically recalculate active scholarships.`,
      confirmLabel: 'Recalculate Term',
      variant: 'primary',
    });
    if (!ok) return;

    setRecalculating(true);
    setRecalcResult(null);
    try {
      const res = await api.post<RecalcResult>('/api/policies/pricing/recalculate-term', {
        academic_year: activeAcademicYear,
        term: activeTerm,
      }, { timeout: BULK_TIMEOUT_MS });
      setRecalcResult(res.data);
      toast.success(res.data.message);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to recalculate active term.'));
    } finally {
      setRecalculating(false);
    }
  };

  const yearChoices = Array.from(new Set([...pricingYears, selectedAy, activeAcademicYear].filter(Boolean))).sort().reverse();
  const copyChoices = yearChoices.filter((y) => y !== selectedAy);

  return (
    <div className="stack-lg animate-fade-in">
      <div className="card stack-md">
        <div className="pol-pricing-toolbar">
          <div className="pol-pricing-controls">
            <div className="form-group">
              <label>Academic Year</label>
              <div className="row-gap">
                <select
                  value={selectedAy}
                  onChange={(e) => {
                    setLoading(true);
                    setSelectedCohort('');
                    setSelectedAy(e.target.value);
                  }}
                  style={{ minWidth: '150px' }}
                >
                  {yearChoices.map((y) => (
                    <option key={y} value={y}>{y}</option>
                  ))}
                </select>
                {selectedAy === activeAcademicYear && (
                  <span className="badge badge-success">Active Year</span>
                )}
              </div>
            </div>

            {isAdmin && (
              <div className="form-group">
                <label>Add Academic Year</label>
                <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                  <input
                    type="text"
                    placeholder={`e.g. ${currentAcademicYear()}`}
                    value={newYearInput}
                    onChange={(e) => setNewYearInput(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && handleAddYear()}
                    style={{ width: '140px' }}
                  />
                  <button type="button" className="btn-secondary" onClick={handleAddYear}>
                    <Plus size={14} /> Add Year
                  </button>
                </div>
              </div>
            )}
          </div>

          {isAdmin ? (
            <button type="button" className="btn-primary" onClick={handleSavePolicy} disabled={saving || loading}>
              {saving ? <span className="spinner-small" /> : <Save size={15} />} Save Price Policy
            </button>
          ) : (
            <span className="badge badge-info">Read-Only &middot; System Admin only</span>
          )}
        </div>

        <div className="pol-currency-bar">
          <div className="pol-currency-tabs" role="tablist" aria-label="Student nationality currency">
            <button
              type="button"
              role="tab"
              aria-selected={currencyTab === 'EGP'}
              className={`pol-currency-btn ${currencyTab === 'EGP' ? 'active' : ''}`}
              onClick={() => setCurrencyTab('EGP')}
            >
              Egyptian Students (EGP)
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={currencyTab === 'USD'}
              className={`pol-currency-btn ${currencyTab === 'USD' ? 'active' : ''}`}
              onClick={() => setCurrencyTab('USD')}
            >
              Non-Egyptian Students (USD)
            </button>
          </div>
            <span className="text-muted" style={{ fontSize: '0.78rem' }}>
              {currencyTab === 'EGP'
                ? 'Applied automatically to Egyptian students (EGP). Save writes both EGP and USD tabs together.'
                : 'Applied automatically to Non-Egyptian / International students (USD). Save writes both EGP and USD tabs together.'}
            </span>
          </div>

          <div className="pol-copy-panel" style={{ justifyContent: 'space-between', alignItems: 'center' }}>
            <div>
              <strong>Reporting FX Rate (USD &rarr; EGP)</strong>
              <p className="text-muted" style={{ margin: '2px 0 0', fontSize: '0.8rem' }}>
                Used across Management Reports and Executive Dashboard to convert Non-Egyptian USD tuition and payments to EGP.
              </p>
            </div>
            {isAdmin ? (
              <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
                <span className="text-muted" style={{ fontSize: '0.84rem', whiteSpace: 'nowrap' }}>1 USD =</span>
                <input
                  type="number"
                  min="0.01"
                  step="0.1"
                  value={usdRateInput}
                  onChange={(e) => setUsdRateDraft(e.target.value)}
                  style={{ width: '100px' }}
                  aria-label="USD to EGP exchange rate"
                />
                <span className="text-muted" style={{ fontSize: '0.84rem' }}>EGP</span>
                <button type="button" className="btn-secondary" onClick={handleSaveUsdRate} disabled={savingUsdRate}>
                  {savingUsdRate ? <span className="spinner-small" /> : <Save size={14} />} Save FX Rate
                </button>
              </div>
            ) : (
              <span className="badge badge-info">1 USD = {usdToEgp} EGP</span>
            )}
          </div>

        {isAdmin && copyChoices.length > 0 && (
          <div className="pol-copy-panel">
            <div className="form-group">
              <label>Copy From Year</label>
              <select value={copySourceYear} onChange={(e) => setCopySourceYear(e.target.value)}>
                <option value="">-- Select Source Year --</option>
                {copyChoices.map((y) => <option key={y} value={y}>{y}</option>)}
              </select>
            </div>
            <div className="form-group" style={{ width: '130px' }}>
              <label>% Adjustment</label>
              <input
                type="number"
                step="0.5"
                value={copyPct}
                onChange={(e) => setCopyPct(e.target.value)}
              />
            </div>
            <label className="checkbox-label" style={{ paddingBottom: '6px' }}>
              <input
                type="checkbox"
                checked={copyOverwrite}
                onChange={(e) => setCopyOverwrite(e.target.checked)}
              />
              Overwrite existing
            </label>
            <button type="button" className="btn-secondary" onClick={handleCopyFromYear} disabled={copying || !copySourceYear}>
              {copying ? <span className="spinner-small" /> : <Copy size={14} />} Copy to {selectedAy}
            </button>
          </div>
        )}

            {isUgWorkspace && (
            <div className="pol-currency-bar">
              <div className="pol-cohort-bar">
                <span className="pol-cohort-label">UG Cohort:</span>
                <div className="pol-currency-tabs" role="tablist" aria-label="UG admit year cohort">
                  {cohorts.map((coh) => {
                    const colMap = ugDrafts[coh] || {};
                    const hasRates = colleges.some((c) => {
                      const u = colMap[c];
                      return u && (u.egp.trim() !== '' || u.usd.trim() !== '');
                    });
                    return (
                      <button
                        key={coh}
                        type="button"
                        role="tab"
                        aria-selected={activeCohort === coh}
                        className={`pol-currency-btn ${activeCohort === coh ? 'active' : ''}`}
                        onClick={() => setSelectedCohort(coh)}
                      >
                        {formatCohortLabel(coh)}
                        {hasRates && <span className="pol-cohort-dot" aria-hidden="true" />}
                      </button>
                    );
                  })}
                </div>
              </div>
              <span className="text-muted" style={{ fontSize: '0.78rem' }}>
                Matches each UG student&apos;s Admit Year (e.g. 2021 uses Before 2023). Save stores all cohorts together.
              </span>
            </div>
            )}

        {loading ? (
          <div style={{ display: 'flex', justifyContent: 'center', padding: '28px' }}>
            <span className="spinner-large" />
          </div>
        ) : (
          <div className="table-wrapper">
            <table className="data-table">
              <thead>
                <tr>
                  <th>College</th>
                  {isUgWorkspace ? (
                    <>
                      <th>UG Rate / CH &mdash; {formatCohortLabel(activeCohort)} ({currencyTab})</th>
                      <th>Notes ({formatCohortLabel(activeCohort)})</th>
                    </>
                  ) : (
                    <>
                      <th>PG Rate / CH ({currencyTab})</th>
                      <th>PG Remedial / CH ({currencyTab})</th>
                      <th>Notes</th>
                    </>
                  )}
                  <th>Last Updated</th>
                </tr>
              </thead>
              <tbody>
                {colleges.map((col) => {
                  const ugRow = (ugDrafts[activeCohort] && ugDrafts[activeCohort][col]) || emptyUgDraft();
                  const pgRow = pgDrafts[col] || emptyPgDraft();
                  const ugField = currencyTab === 'EGP' ? 'egp' : 'usd';
                  const pgField = currencyTab === 'EGP' ? 'egp' : 'usd';
                  const remField = currencyTab === 'EGP' ? 'remEgp' : 'remUsd';
                  const ugVal = ugRow[ugField];
                  const pgVal = pgRow[pgField];
                  const remVal = pgRow[remField];
                  const noteVal = isUgWorkspace ? ugRow.notes : pgRow.notes;
                  const lastAt = isUgWorkspace ? ugRow.updatedAt : pgRow.updatedAt;
                  const lastBy = isUgWorkspace ? ugRow.updatedBy : pgRow.updatedBy;
                  const step = currencyTab === 'EGP' ? '50' : '5';
                  return (
                    <tr key={col}>
                      <td><strong>{col}</strong></td>
                      {isUgWorkspace ? (
                        <td>
                          {isAdmin ? (
                            <input
                              type="number"
                              min="0"
                              step={step}
                              className="pol-rate-input"
                              placeholder="Not set"
                              value={ugVal}
                              onChange={(e) => updateUgDraft(activeCohort, col, ugField, e.target.value)}
                            />
                          ) : (
                            <span className="numeric">{ugVal ? `${Number(ugVal).toLocaleString()} ${currencyTab}` : '—'}</span>
                          )}
                        </td>
                      ) : (
                        <>
                          <td>
                            {isAdmin ? (
                              <input
                                type="number"
                                min="0"
                                step={step}
                                className="pol-rate-input"
                                placeholder="Not set"
                                value={pgVal}
                                onChange={(e) => updatePgDraft(col, pgField, e.target.value)}
                              />
                            ) : (
                              <span className="numeric">{pgVal ? `${Number(pgVal).toLocaleString()} ${currencyTab}` : '—'}</span>
                            )}
                          </td>
                          <td>
                            {isAdmin ? (
                              <input
                                type="number"
                                min="0"
                                step={step}
                                className="pol-rate-input"
                                placeholder="Optional"
                                value={remVal}
                                onChange={(e) => updatePgDraft(col, remField, e.target.value)}
                              />
                            ) : (
                              <span className="numeric">{remVal ? `${Number(remVal).toLocaleString()} ${currencyTab}` : '—'}</span>
                            )}
                          </td>
                        </>
                      )}
                      <td>
                        {isAdmin ? (
                          <input
                            type="text"
                            placeholder="Optional note..."
                            value={noteVal}
                            onChange={(e) =>
                              isUgWorkspace
                                ? updateUgDraft(activeCohort, col, 'notes', e.target.value)
                                : updatePgDraft(col, 'notes', e.target.value)
                            }
                          />
                        ) : (
                          <span>{noteVal || '—'}</span>
                        )}
                      </td>
                      <td className="text-muted" style={{ fontSize: '0.78rem', whiteSpace: 'nowrap' }}>
                        {lastAt
                          ? `${new Date(lastAt).toLocaleDateString()}${lastBy ? ` (${lastBy})` : ''}`
                          : '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {isAdmin && selectedAy === activeAcademicYear && (
        <div className="card stack-md">
          <div className="row-between" style={{ flexWrap: 'wrap', gap: '12px' }}>
            <div>
              <h3 className="card-title"><RefreshCw size={17} /> Recalculate Active Term Tuition &amp; Scholarships</h3>
              <p className="text-muted" style={{ margin: '4px 0 0', fontSize: '0.86rem' }}>
                If you updated rates after billing hours were already uploaded for <strong>{activeTerm} {activeTxYear} ({activeAcademicYear})</strong>,
                run recalculation to post tuition deltas and automatically update active scholarships.
              </p>
            </div>
            <button type="button" className="btn-primary" onClick={handleRecalculateTerm} disabled={recalculating}>
              {recalculating ? <span className="spinner-small" /> : <RefreshCw size={15} />} Recalculate {activeTerm} {activeTxYear}
            </button>
          </div>

          {recalcResult && (
            <div className="alert alert-success animate-fade-in" style={{ marginBottom: 0 }}>
              <div className="alert-body">
                <CheckCircle size={18} />
                <span>
                  {recalcResult.message} (Scanned: {recalcResult.students_scanned}, Tuition adjustments: {recalcResult.recalculated_count},
                  Scholarship adjustments: {recalcResult.scholarship_adjustments_count}
                  {recalcResult.skipped_missing_rate > 0 ? `, Skipped missing rate: ${recalcResult.skipped_missing_rate}` : ''}
                  {recalcResult.batch_id ? `, Batch: ${recalcResult.batch_id}` : ''})
                </span>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
