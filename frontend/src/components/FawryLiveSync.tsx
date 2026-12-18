import { useCallback, useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { RefreshCw, CheckCircle2, Lock, AlertCircle, Send, Search, Filter, ListFilter, X, Plus } from 'lucide-react';
import './FawryLiveSync.css';
import { api, BULK_TIMEOUT_MS } from '../utils/api';
import { useDebouncedValue } from '../utils/useDebouncedValue';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { isAccountantOrAdmin } from '../utils/auth';
import { getApiErrorMessage } from '../utils/apiError';
import { currentTxYear } from '../utils/academicYear';

interface ClosedPeriod {
  period_month: string;
  closed_by?: string | null;
  closed_at?: string | null;
}

interface SyncStatus {
  connected: boolean;
  closed_periods: ClosedPeriod[];
  student_master_count: number;
  active_term_banks?: string[];
  active_term?: string;
  active_academic_year?: string;
  active_tx_year?: number;
}

type SyncSource = 'fawry' | 'bm';
type AllocationMode = 'auto' | 'manual';

interface PaymentAllocationSlice {
  term: string;
  academic_year: number;
  amount: number;
}

interface PendingPayment {
  reference_number: string;
  /** Null for BM deposits not matched to a student yet. */
  student_id: number | null;
  student_name: string;
  college: string | null;
  payment_date: string;
  amount: number;
  bank: string;
  item_name: string;
  mapping: string;
  is_settled: boolean;
  erp_batch_number: string | null;
  // One Fawry payment can hold several items; `amount` is their total.
  items?: { item_name: string; mapping: string; amount: number }[];
  currency?: string;
  /** False for BM deposits that can't be posted yet (see block_reason). */
  postable?: boolean;
  block_reason?: string | null;
  module_status?: 'current' | 'both' | 'other' | 'unregistered';
  description?: string;
  allocation_rule?: 'active_first' | 'oldest_first' | null;
  allocations?: PaymentAllocationSlice[];
}

const isPostable = (p: PendingPayment) => p.postable !== false;

interface TextFilters {
  search: string;
  bank: string;
  itemName: string;
  minAmount: string;
  maxAmount: string;
  studentIds: string;
  refs: string;
  limit: number;
}

const EMPTY_FILTERS: TextFilters = {
  search: '',
  bank: '',
  itemName: '',
  minAmount: '',
  maxAmount: '',
  studentIds: '',
  refs: '',
  // Same window as the top bar's Unposted counter (latest 2000), so every
  // payment it counts is listed here.
  limit: 2000,
};

/** Split a pasted list (one per line, or separated by commas, semicolons or spaces). */
const splitList = (raw: string): string[] =>
  Array.from(new Set(raw.split(/[\s,;]+/).map(s => s.trim()).filter(Boolean)));

const toAmount = (raw: string): number | null => {
  if (!raw.trim()) return null;
  const n = Number(raw.replace(/,/g, ''));
  return Number.isFinite(n) ? n : null;
};

const isoDate = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

const DATE_PRESETS: { key: string; label: string; range: () => [string, string] }[] = [
  { key: 'today', label: 'Today', range: () => { const t = isoDate(new Date()); return [t, t]; } },
  {
    key: '7d', label: '7d', range: () => {
      const end = new Date();
      const start = new Date();
      start.setDate(end.getDate() - 6);
      return [isoDate(start), isoDate(end)];
    },
  },
  {
    key: 'month', label: 'Month', range: () => {
      const now = new Date();
      return [isoDate(new Date(now.getFullYear(), now.getMonth(), 1)), isoDate(now)];
    },
  },
  {
    key: 'last', label: 'Last Mo', range: () => {
      const now = new Date();
      return [
        isoDate(new Date(now.getFullYear(), now.getMonth() - 1, 1)),
        isoDate(new Date(now.getFullYear(), now.getMonth(), 0)),
      ];
    },
  },
  { key: 'all', label: 'All', range: () => ['', ''] },
];

export default function FawryLiveSync({ initialSource = 'fawry' }: { initialSource?: SyncSource } = {}) {
  const { lookups } = useLookups();
  const { toast } = useToast();
  const canPost = isAccountantOrAdmin();

  const [status, setStatus] = useState<SyncStatus | null>(null);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [posting, setPosting] = useState(false);

  // Fawry payments, or Banque Misr USD deposits (always posted as tuition).
  const [source, setSource] = useState<SyncSource>(initialSource);
  const isBm = source === 'bm';
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [mapping, setMapping] = useState('Tuition');
  const [settledOnly, setSettledOnly] = useState(true);
  // Dates reload the preview once typing stops, not on every keystroke.
  const queryStartDate = useDebouncedValue(startDate);
  const queryEndDate = useDebouncedValue(endDate);

  const [allocationMode, setAllocationMode] = useState<AllocationMode>('auto');
  const [termOverride, setTermOverride] = useState<string | null>(null);
  const [yearOverride, setYearOverride] = useState<number | null>(null);
  const term = termOverride ?? lookups.active_term ?? lookups.terms[1] ?? lookups.terms[0] ?? 'Spring';
  const year = yearOverride ?? lookups.active_tx_year ?? Number(lookups.years[0] || currentTxYear());

  const [activeTermBanks, setActiveTermBanks] = useState<string[]>(['ADIB64']);
  const [newBankInput, setNewBankInput] = useState('');
  const [savingBanks, setSavingBanks] = useState(false);

  const [pending, setPending] = useState<PendingPayment[]>([]);
  const [alreadySyncedCount, setAlreadySyncedCount] = useState(0);
  const [migratedCount, setMigratedCount] = useState(0);
  const [totalPendingAmount, setTotalPendingAmount] = useState(0);
  const [previewCurrency, setPreviewCurrency] = useState('EGP');
  const [unmatchedStudentCount, setUnmatchedStudentCount] = useState(0);
  const [showOtherModule, setShowOtherModule] = useState(false);
  const [hiddenOtherModuleCount, setHiddenOtherModuleCount] = useState(0);
  const [otherWorkspace, setOtherWorkspace] = useState<string>('ug');
  const [selectedRefs, setSelectedRefs] = useState<Set<string>>(new Set());

  // Text filters are edited in `draft` and only sent when applied (Apply / Enter).
  const [draft, setDraft] = useState<TextFilters>(EMPTY_FILTERS);
  const [applied, setApplied] = useState<TextFilters>(EMPTY_FILTERS);
  const [showRefBox, setShowRefBox] = useState(false);
  const [refReport, setRefReport] = useState<{ alreadySynced: string[]; unmatched: string[]; migrated: string[] }>({
    alreadySynced: [],
    unmatched: [],
    migrated: [],
  });

  const setDraftField = <K extends keyof TextFilters>(key: K, value: TextFilters[K]) =>
    setDraft(prev => ({ ...prev, [key]: value }));
  const applyFilters = () => setApplied({ ...draft });
  const clearFilters = () => {
    setDraft(EMPTY_FILTERS);
    setApplied(EMPTY_FILTERS);
    setStartDate('');
    setEndDate('');
  };
  const onFilterKey = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      applyFilters();
    }
  };

  const pastedRefCount = splitList(draft.refs).length;
  const activeFilterCount =
    [applied.search, applied.bank, applied.itemName, applied.minAmount, applied.maxAmount, applied.studentIds, applied.refs]
      .filter(v => v.trim()).length + (startDate || endDate ? 1 : 0);
  const hasUnappliedChanges = JSON.stringify(draft) !== JSON.stringify(applied);

  // Only the newest load may fill the table: applying a filter cancels a slower,
  // older load (e.g. the unfiltered first load) so it can't overwrite the result.
  const loadAbortRef = useRef<AbortController | null>(null);
  useEffect(() => () => loadAbortRef.current?.abort(), []);

  const loadStatusAndPreview = useCallback(async () => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    setLoadingPreview(true);
    try {
      const body = {
        source,
        settled_only: settledOnly,
        mapping,
        include_other_module: showOtherModule,
        start_date: queryStartDate || null,
        end_date: queryEndDate || null,
        limit: applied.limit,
        reference_numbers: splitList(applied.refs),
        student_ids: splitList(applied.studentIds),
        search: applied.search.trim() || null,
        bank: applied.bank.trim() || null,
        item_name: applied.itemName.trim() || null,
        min_amount: toAmount(applied.minAmount),
        max_amount: toAmount(applied.maxAmount),
      };

      // Status and preview are independent, so they load side by side.
      const statusPromise = api.get<SyncStatus>('/api/fawry-sync/status', { signal: controller.signal });
      const previewPromise = api.post<{
        connected: boolean;
        pending: PendingPayment[];
        already_synced_count: number;
        hidden_other_module_count?: number;
        other_workspace?: string;
        total_pending_amount: number;
        already_synced_refs?: string[];
        unmatched_refs?: string[];
        migrated_count?: number;
        migrated_refs?: string[];
        currency?: string;
        unmatched_student_count?: number;
        active_term_banks?: string[];
      }>('/api/fawry-sync/preview', body, { timeout: BULK_TIMEOUT_MS, signal: controller.signal });
      const [statusRes, prevRes] = await Promise.all([statusPromise, previewPromise]);
      if (controller.signal.aborted) return;

      setStatus(statusRes.data);
      if (prevRes.data.active_term_banks?.length) {
        setActiveTermBanks(prevRes.data.active_term_banks);
      } else if (statusRes.data.active_term_banks?.length) {
        setActiveTermBanks(statusRes.data.active_term_banks);
      }
      if (!statusRes.data.connected) {
        setPending([]);
        setSelectedRefs(new Set());
        return;
      }

      const rows = prevRes.data.pending || [];
      setPending(rows);
      setAlreadySyncedCount(prevRes.data.already_synced_count || 0);
      setHiddenOtherModuleCount(prevRes.data.hidden_other_module_count || 0);
      if (prevRes.data.other_workspace) setOtherWorkspace(prevRes.data.other_workspace);
      setTotalPendingAmount(prevRes.data.total_pending_amount || 0);
      setSelectedRefs(new Set(rows.filter(isPostable).map(r => r.reference_number)));
      setMigratedCount(prevRes.data.migrated_count || 0);
      setPreviewCurrency(prevRes.data.currency || (source === 'bm' ? 'USD' : 'EGP'));
      setUnmatchedStudentCount(prevRes.data.unmatched_student_count || 0);
      setRefReport({
        alreadySynced: prevRes.data.already_synced_refs || [],
        unmatched: prevRes.data.unmatched_refs || [],
        migrated: prevRes.data.migrated_refs || [],
      });
    } catch (err: unknown) {
      if (axios.isCancel(err) || controller.signal.aborted) return;
      toast.error(getApiErrorMessage(err, 'Failed to load Student Payments Database payments.'));
    } finally {
      if (loadAbortRef.current === controller) setLoadingPreview(false);
    }
  }, [applied, queryEndDate, mapping, settledOnly, showOtherModule, queryStartDate, source, toast]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadStatusAndPreview();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [loadStatusAndPreview]);

  const toggleAll = (checked: boolean) => {
    if (checked) {
      setSelectedRefs(new Set(pending.filter(isPostable).map(p => p.reference_number)));
    } else {
      setSelectedRefs(new Set());
    }
  };

  const toggleOne = (ref: string) => {
    setSelectedRefs(prev => {
      const next = new Set(prev);
      if (next.has(ref)) next.delete(ref);
      else next.add(ref);
      return next;
    });
  };

  const saveActiveTermBanks = async (nextBanks: string[]) => {
    if (!canPost || nextBanks.length === 0) return;
    setSavingBanks(true);
    try {
      const res = await api.put<{ active_term_banks: string[] }>('/api/fawry-sync/allocation-config', {
        active_term_banks: nextBanks,
      });
      setActiveTermBanks(res.data.active_term_banks);
      toast.success(`Active-term integration banks updated: ${res.data.active_term_banks.join(', ')}`);
      void loadStatusAndPreview();
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to update integration bank rules.'));
    } finally {
      setSavingBanks(false);
    }
  };

  const handleAddBankToken = () => {
    const token = newBankInput.trim();
    if (!token) return;
    if (activeTermBanks.some(b => b.toLowerCase() === token.toLowerCase())) {
      setNewBankInput('');
      return;
    }
    setNewBankInput('');
    void saveActiveTermBanks([...activeTermBanks, token]);
  };

  const handleRemoveBankToken = (token: string) => {
    if (activeTermBanks.length <= 1) {
      toast.warning('Keep at least one active-term integration bank.');
      return;
    }
    void saveActiveTermBanks(activeTermBanks.filter(b => b !== token));
  };

  const handlePostSelected = async () => {
    if (!canPost) {
      toast.warning('Accountant or Admin role is required to post live Fawry payments.');
      return;
    }
    if (selectedRefs.size === 0) {
      toast.warning('Select at least one payment to post.');
      return;
    }

    setPosting(true);
    try {
      const res = await api.post<{
        posted_count: number;
        auto_other_fees_count?: number;
        skipped_count: number;
        batch_id: string | null;
        total_amount: number;
        totals_by_currency?: Record<string, number>;
        split_count?: number;
      }>('/api/fawry-sync/post', {
        source,
        term,
        year,
        allocation_mode: allocationMode,
        reference_numbers: Array.from(selectedRefs),
      }, { timeout: BULK_TIMEOUT_MS });

      const autoFees = res.data.auto_other_fees_count ?? 0;
      const splitCount = res.data.split_count ?? 0;
      const totals = res.data.totals_by_currency
        ? Object.entries(res.data.totals_by_currency).map(([cur, v]) => `${v.toLocaleString()} ${cur}`).join(' + ')
        : `${res.data.total_amount.toLocaleString()} EGP`;
      if (res.data.posted_count === 0) {
        toast.warning(`Nothing posted: ${res.data.skipped_count} payment(s) were already posted or can't be posted.`);
      } else {
        toast.success(
          `Posted ${res.data.posted_count} ${isBm ? 'BM deposit(s) as tuition' : 'payment(s)'}` +
            (splitCount > 0 ? ` (${splitCount} split across semesters)` : '') +
            (autoFees > 0 ? ` + ${autoFees} Other Fees invoice(s)` : '') +
            ` (${totals || '0'}) as batch ${res.data.batch_id}.`
        );
        window.dispatchEvent(new Event('ar-payment-plan-alarms-refresh'));
        window.dispatchEvent(new Event('ar-payments-inbox-refresh'));
      }
      void loadStatusAndPreview();
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, isBm ? 'Failed to post BM deposits.' : 'Failed to post Fawry payments.'));
    } finally {
      setPosting(false);
    }
  };

  if (status && !status.connected) {
    return (
      <div className="card">
        <div className="alert alert-warning" style={{ marginBottom: 0 }}>
          <div className="alert-body">
            <AlertCircle size={18} />
            <div>
              <strong>Student Payments Database Not Connected</strong>
              <div>Configure <code>AUTH_TURSO_DATABASE_URL</code> and <code>AUTH_TURSO_AUTH_TOKEN</code> on the backend to enable one-click payment sync.</div>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const selectedAmount = pending
    .filter(p => selectedRefs.has(p.reference_number))
    .reduce((acc, p) => acc + p.amount, 0);
  const postablePending = pending.filter(isPostable);
  // Amount labels: EGP for Fawry; the deposits' currency for BM (USD).
  const amountCurrency = isBm ? (previewCurrency === 'mixed' ? '' : previewCurrency) : 'EGP';
  const withCurrency = (label: string) => (amountCurrency ? `${label} (${amountCurrency})` : label);
  const money = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });

  return (
    <div className="stack-lg animate-fade-in">
      {status && status.closed_periods.length > 0 && (
        <div className="alert alert-info" style={{ marginBottom: 0 }}>
          <div className="alert-body">
            <Lock size={16} />
            <div>
              <strong>Shared Period Locks Active:</strong>{' '}
              {status.closed_periods.map(p => p.period_month).join(', ')} — transactions dated inside locked months cannot be posted or modified.
            </div>
          </div>
        </div>
      )}

      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title">Pull Valid Payments from Student Payments Database</h3>
          <button type="button" className="btn-secondary btn-sm" onClick={loadStatusAndPreview} disabled={loadingPreview}>
            <RefreshCw size={14} className={loadingPreview ? 'spin' : ''} /> Refresh Preview
          </button>
        </div>

        <div className="filter-bar">
          <div className="form-group">
            <label>Source</label>
            <select
              value={source}
              onChange={e => {
                setPending([]);
                setSelectedRefs(new Set());
                setSource(e.target.value as SyncSource);
              }}
            >
              <option value="fawry">Fawry payments</option>
              <option value="bm">BM USD deposits</option>
            </select>
          </div>
          <div className="form-group">
            <label>From Date</label>
            <input type="date" value={startDate} onChange={e => setStartDate(e.target.value)} />
          </div>
          <div className="form-group">
            <label>To Date</label>
            <input type="date" value={endDate} onChange={e => setEndDate(e.target.value)} />
          </div>
          <div className="form-group">
            <label>Mapping</label>
            {isBm ? (
              <select value="Tuition" disabled title="BM deposits always post as tuition">
                <option value="Tuition">Tuition (always)</option>
              </select>
            ) : (
              <select value={mapping} onChange={e => setMapping(e.target.value)}>
                <option value="Tuition">Tuition</option>
                <option value="Other Fees">Other Fees (Auto-Invoice + Payment)</option>
                <option value="All">All Valid Mappings</option>
              </select>
            )}
          </div>
          <div className="form-group">
            <label>Allocation Mode</label>
            <select value={allocationMode} onChange={e => setAllocationMode(e.target.value as AllocationMode)}>
              <option value="auto">Smart Auto (By Bank)</option>
              <option value="manual">Manual (Single Term)</option>
            </select>
          </div>
          {allocationMode === 'manual' && (
            <>
              <div className="form-group">
                <label>Post To Term</label>
                <select value={term} onChange={e => setTermOverride(e.target.value)}>
                  {lookups.terms.map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label>Post To Year</label>
                <select value={year} onChange={e => setYearOverride(Number(e.target.value))}>
                  {lookups.years.map(y => <option key={y} value={y}>{y}</option>)}
                </select>
              </div>
            </>
          )}
          {!isBm && (
            <label className="checkbox-label" style={{ alignSelf: 'flex-end', paddingBottom: '8px' }}>
              <input type="checkbox" checked={settledOnly} onChange={e => setSettledOnly(e.target.checked)} />
              Settled Only
            </label>
          )}
        </div>

        {allocationMode === 'auto' && (
          <div className="fls-alloc-bar">
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.5rem' }}>
              <strong>Active-First Banks ({status?.active_term || term} {status?.active_academic_year || year}):</strong>
              <span className="fls-bank-chips">
                {activeTermBanks.map(b => (
                  <span key={b} className="fls-bank-chip">
                    {b}
                    {canPost && activeTermBanks.length > 1 && (
                      <button
                        type="button"
                        disabled={savingBanks}
                        onClick={() => handleRemoveBankToken(b)}
                        title={`Remove ${b} from active-term first banks`}
                        aria-label={`Remove ${b}`}
                      >
                        <X size={12} />
                      </button>
                    )}
                  </span>
                ))}
              </span>
              {canPost && (
                <span className="fls-bank-add">
                  <input
                    type="text"
                    value={newBankInput}
                    onChange={e => setNewBankInput(e.target.value)}
                    onKeyDown={e => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        handleAddBankToken();
                      }
                    }}
                    placeholder="Add bank e.g. BM"
                    disabled={savingBanks}
                  />
                  <button
                    type="button"
                    className="btn-secondary btn-sm"
                    onClick={handleAddBankToken}
                    disabled={savingBanks || !newBankInput.trim()}
                    title="Add online integration bank (settles active term first)"
                  >
                    <Plus size={12} /> Add
                  </button>
                </span>
              )}
            </div>
            <span className="text-muted">
              Other banks (e.g. ADCB136) settle <strong>oldest unsettled semester first</strong>.
            </span>
          </div>
        )}

        <div className="fls-presets">
          <span className="text-muted">Date:</span>
          {DATE_PRESETS.map(p => (
            <button
              key={p.key}
              type="button"
              className="btn-ghost btn-sm"
              onClick={() => {
                const [s, e] = p.range();
                setStartDate(s);
                setEndDate(e);
              }}
            >
              {p.label}
            </button>
          ))}
        </div>

        <div className="filter-bar">
          <div className="form-group fls-search">
            <label>Search</label>
            <div className="fls-input-icon">
              <Search size={14} />
              <input
                type="text"
                value={draft.search}
                onChange={e => setDraftField('search', e.target.value)}
                onKeyDown={onFilterKey}
                placeholder={isBm ? 'Ref #, Student ID, name or description…' : 'Ref #, Student ID, Mobile, Item or Mapping…'}
              />
            </div>
          </div>
          <div className="form-group">
            <label>Student ID(s)</label>
            <input
              type="text"
              value={draft.studentIds}
              onChange={e => setDraftField('studentIds', e.target.value)}
              onKeyDown={onFilterKey}
              placeholder="e.g. 251001765, 251002937"
            />
          </div>
          {!isBm && <div className="form-group">
            <label>Bank</label>
            <input
              type="text"
              value={draft.bank}
              onChange={e => setDraftField('bank', e.target.value)}
              onKeyDown={onFilterKey}
              placeholder="e.g. CIB"
            />
          </div>}
          {!isBm && <div className="form-group">
            <label>Item Name</label>
            <input
              type="text"
              value={draft.itemName}
              onChange={e => setDraftField('itemName', e.target.value)}
              onKeyDown={onFilterKey}
              placeholder="contains…"
            />
          </div>}
          <div className="form-group fls-amount">
            <label>{isBm ? 'Amount (USD)' : 'Amount (EGP)'}</label>
            <div className="fls-range">
              <input
                type="text"
                inputMode="decimal"
                value={draft.minAmount}
                onChange={e => setDraftField('minAmount', e.target.value)}
                onKeyDown={onFilterKey}
                placeholder="Min"
                aria-label="Minimum amount"
              />
              <span className="text-muted">–</span>
              <input
                type="text"
                inputMode="decimal"
                value={draft.maxAmount}
                onChange={e => setDraftField('maxAmount', e.target.value)}
                onKeyDown={onFilterKey}
                placeholder="Max"
                aria-label="Maximum amount"
              />
            </div>
          </div>
          <div className="form-group fls-limit">
            <label>Max Rows</label>
            <select value={draft.limit} onChange={e => setDraftField('limit', Number(e.target.value))}>
              {[100, 250, 500, 1000, 2000].map(n => <option key={n} value={n}>{n}</option>)}
            </select>
          </div>
        </div>

        {showRefBox && (
          <div className="form-group">
            <label>
              Reference Numbers{pastedRefCount > 0 ? ` (${pastedRefCount})` : ''}
            </label>
            <textarea
              rows={4}
              value={draft.refs}
              onChange={e => setDraftField('refs', e.target.value)}
              placeholder={`Paste ${isBm ? 'BM' : 'Fawry'} reference numbers — one per line, or separated by commas or spaces (up to 2,000).`}
              className="fls-refs"
            />
          </div>
        )}

        <div className="row-between" style={{ flexWrap: 'wrap', gap: '8px' }}>
          <button type="button" className="btn-ghost btn-sm" onClick={() => setShowRefBox(v => !v)}>
            <ListFilter size={14} /> {showRefBox ? 'Hide reference list' : 'Filter by reference list'}
            {!showRefBox && pastedRefCount > 0 ? ` (${pastedRefCount})` : ''}
          </button>
          <div className="row-gap">
            {activeFilterCount > 0 && (
              <span className="text-muted" style={{ fontSize: '0.8rem' }}>
                {activeFilterCount} filter{activeFilterCount === 1 ? '' : 's'} active
              </span>
            )}
            <button type="button" className="btn-secondary btn-sm" onClick={clearFilters}>
              <X size={14} /> Clear
            </button>
            <button type="button" className="btn-primary btn-sm" onClick={applyFilters} disabled={loadingPreview}>
              <Filter size={14} /> Apply{hasUnappliedChanges ? ' *' : ''}
            </button>
          </div>
        </div>

        {(refReport.unmatched.length > 0 || refReport.alreadySynced.length > 0 || refReport.migrated.length > 0) && (
          <div className="alert alert-warning" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <AlertCircle size={16} />
              <div className="stack-sm">
                {refReport.alreadySynced.length > 0 && (
                  <div>
                    <strong>{refReport.alreadySynced.length} already posted:</strong>{' '}
                    <span className="numeric">{refReport.alreadySynced.join(', ')}</span>
                  </div>
                )}
                {refReport.migrated.length > 0 && (
                  <div>
                    <strong>{refReport.migrated.length} already in migrated history:</strong>{' '}
                    <span className="numeric">{refReport.migrated.join(', ')}</span>
                    <div className="text-muted" style={{ fontSize: '0.8rem' }}>
                      These were brought over from the old PG system and cannot be linked again.
                    </div>
                  </div>
                )}
                {refReport.unmatched.length > 0 && (
                  <div>
                    <strong>{refReport.unmatched.length} not found:</strong>{' '}
                    <span className="numeric">{refReport.unmatched.join(', ')}</span>
                    <div className="text-muted" style={{ fontSize: '0.8rem' }}>
                      {isBm
                        ? 'Not in the BM deposits, or outside the dates and filters above.'
                        : 'Not in the Student Payments Database, not valid/paid, or excluded by the filters above (Mapping, dates, Settled Only).'}
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
        {isBm && (
          <div className="alert alert-info" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <CheckCircle2 size={16} />
              <span>
                BM deposits post as <strong>Tuition</strong> payments in their own currency (USD). Deposits not matched to a
                student are listed but can&apos;t be posted until they are matched in the Student Payments Database.
              </span>
            </div>
          </div>
        )}
        {!isBm && (mapping === 'Other Fees' || mapping === 'All') && (
          <div className="alert alert-info" style={{ marginBottom: 0 }}>
            <div className="alert-body">
              <CheckCircle2 size={16} />
              <span>
                Payments mapped as <strong>Other Fees</strong> automatically generate a matching Other Fees invoice (with the same item name &amp; amount) so revenue is recognized and student balances stay neutral.
              </span>
            </div>
          </div>
        )}
      </div>

      <div className="card stack-md">
        <div className="row-between" style={{ flexWrap: 'wrap', gap: '12px' }}>
          <div className="row-gap" style={{ flexWrap: 'wrap' }}>
            <span className="badge badge-info">{postablePending.length} Pending</span>
            {unmatchedStudentCount > 0 && (
              <span className="badge badge-warning" title="Listed for reference; match them to a student in the Student Payments Database first">
                {unmatchedStudentCount} Not Matched to a Student
              </span>
            )}
            <span className="badge badge-success">{alreadySyncedCount} Already Synced</span>
            {migratedCount > 0 && (
              <span className="badge badge-neutral" title="Paid before the migration cut-over and already in the migrated PG history">
                {migratedCount} In Migrated History
              </span>
            )}
            <span className="badge badge-neutral">
              Pending Total: {money(totalPendingAmount)}{amountCurrency ? ` ${amountCurrency}` : ''}
            </span>
            {(hiddenOtherModuleCount > 0 || showOtherModule) && (
              <label className="checkbox-label" style={{ fontSize: '0.82rem', marginLeft: '4px' }}>
                <input
                  type="checkbox"
                  checked={showOtherModule}
                  onChange={e => setShowOtherModule(e.target.checked)}
                />
                Show {otherWorkspace.toUpperCase()}-only payments ({hiddenOtherModuleCount}, locked)
              </label>
            )}
          </div>

          <button
            type="button"
            className="btn-primary"
            disabled={!canPost || posting || selectedRefs.size === 0}
            onClick={handlePostSelected}
            title={canPost ? 'Link selected payments to Finance A/R (they stay in the Student Payments Database; amounts are read live)' : 'Accountant or Admin role required'}
          >
            {posting ? <span className="spinner-small" /> : <Send size={15} />}
            Post {selectedRefs.size} Payment(s) ({money(selectedAmount)}{amountCurrency ? ` ${amountCurrency}` : ''})
          </button>
        </div>

        {!canPost && (
          <div className="text-muted" style={{ fontSize: '0.82rem' }}>
            Viewing preview only — an <strong>Accountant</strong> or <strong>Admin</strong> must click Post.
          </div>
        )}

        {pending.length === 0 ? (
          <div className="empty-state" style={{ padding: '24px 12px' }}>
            <CheckCircle2 size={22} className="text-success" />
            <h4 style={{ margin: '8px 0 4px' }}>All caught up</h4>
            <p className="text-muted" style={{ margin: 0 }}>
              No unsynced {isBm ? 'BM deposits' : 'Fawry payments'} matched your current filters.
            </p>
          </div>
        ) : (
          <div className="table-responsive">
            <table className="data-table">
              <thead>
                <tr>
                  <th style={{ width: '36px' }}>
                    <input
                      type="checkbox"
                      checked={selectedRefs.size === postablePending.length && postablePending.length > 0}
                      onChange={e => toggleAll(e.target.checked)}
                      aria-label="Select all pending payments"
                    />
                  </th>
                  <th>{isBm ? 'BM Ref' : 'Fawry Ref'}</th>
                  <th>Date</th>
                  <th>Student ID</th>
                  <th>Student Name</th>
                  <th>College</th>
                  <th>Bank / Item</th>
                  <th>Allocated Term(s)</th>
                  <th style={{ textAlign: 'right' }}>{withCurrency('Amount')}</th>
                </tr>
              </thead>
              <tbody>
                {pending.map((p, i) => (
                  <tr key={`${p.reference_number}-${i}`} className={isPostable(p) ? undefined : 'fls-blocked'}>
                    <td>
                      <input
                        type="checkbox"
                        checked={selectedRefs.has(p.reference_number)}
                        onChange={() => toggleOne(p.reference_number)}
                        disabled={!isPostable(p)}
                        title={p.block_reason || undefined}
                        aria-label={`Select ${p.reference_number}`}
                      />
                    </td>
                    <td className="numeric">{p.reference_number}</td>
                    <td className="numeric">{p.payment_date || '—'}</td>
                    <td className="numeric">
                      {p.student_id ?? '—'}
                      {p.module_status === 'both' && (
                        <span className="badge badge-info fls-items-badge" title="Student is enrolled in both UG & PG — verify target module before posting">
                          Both UG &amp; PG
                        </span>
                      )}
                      {p.block_reason && <span className="badge badge-warning fls-items-badge">{p.block_reason}</span>}
                    </td>
                    <td>{p.student_name}</td>
                    <td>{p.college || '—'}</td>
                    <td
                      title={(p.items?.length ?? 0) > 1
                        ? p.items!.map(it => `${it.item_name || it.mapping}: ${it.amount.toLocaleString(undefined, { maximumFractionDigits: 2 })}`).join('\n')
                        : p.description || undefined}
                    >
                      {p.bank}{p.item_name ? ` · ${p.item_name}` : ''}
                      {(p.items?.length ?? 0) > 1 && (
                        <span className="badge badge-info fls-items-badge">{p.items!.length} items</span>
                      )}
                    </td>
                    <td>
                      {allocationMode === 'manual' ? (
                        <span className="numeric">{term} {year}</span>
                      ) : !isPostable(p) || !p.allocations?.length ? (
                        <span className="text-muted">—</span>
                      ) : (
                        <div className="fls-alloc-slices">
                          {p.allocations.map((sl, si) => (
                            <span key={`${sl.term}-${sl.academic_year}-${si}`} className="fls-alloc-slice numeric">
                              <span>
                                {sl.term} {sl.academic_year}
                                {p.allocations!.length > 1 ? `: ${money(sl.amount)}` : ''}
                              </span>
                            </span>
                          ))}
                          <span
                            className={`badge ${p.allocation_rule === 'active_first' ? 'badge-info' : 'badge-neutral'}`}
                            style={{ alignSelf: 'flex-start', fontSize: '0.67rem' }}
                          >
                            {p.allocation_rule === 'active_first' ? 'Active First' : 'Oldest First'}
                          </span>
                        </div>
                      )}
                    </td>
                    <td className="numeric" style={{ textAlign: 'right', fontWeight: 600 }}>
                      {p.amount.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      {!amountCurrency && p.currency ? ` ${p.currency}` : ''}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
