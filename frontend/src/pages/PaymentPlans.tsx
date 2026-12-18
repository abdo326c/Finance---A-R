import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Bell,
  CalendarClock,
  CheckCircle2,
  Download,
  Lock,
  Plus,
  RefreshCw,
  Save,
  SlidersHorizontal,
  Trash2,
  Unlock,
  Users,
  X,
} from 'lucide-react';
import PageHeader from '../components/PageHeader';
import { useLookups } from '../context/useLookups';
import { useToast } from '../context/useToast';
import { api } from '../utils/api';
import { getApiErrorMessage } from '../utils/apiError';
import { isAccountantOrAdmin, isAdmin } from '../utils/auth';
import { WORKSPACE_CHANGE_EVENT, getActiveWorkspace } from '../utils/workspace';
import './PaymentPlans.css';
import { currentAcademicYear } from '../utils/academicYear';

export const PAYMENT_PLAN_ALARMS_EVENT = 'ar-payment-plan-alarms-refresh';

interface InstallmentConfig {
  id?: number;
  seq: number;
  label: string;
  percentage: number;
  due_date: string;
  grace_days: number;
}

interface PaymentPlanConfig {
  id: number;
  name: string;
  term: string;
  academic_year: string;
  is_active: boolean;
  tolerance_egp: number;
  tolerance_usd: number;
  late_fee_enabled: boolean;
  late_fee_type: 'fixed' | 'percent';
  late_fee_amount_egp: number;
  late_fee_amount_usd: number;
  late_fee_percent: number;
  hold_enabled: boolean;
  hold_fee_enabled: boolean;
  hold_fee_amount_egp: number;
  hold_fee_amount_usd: number;
  exclude_sponsored: boolean;
  include_prior_arrears: boolean;
  notes: string | null;
  installments: InstallmentConfig[];
}

interface EvaluatedInstallment {
  seq: number;
  label: string;
  percentage: number;
  due_date: string;
  effective_deadline: string;
  grace_days: number;
  target: number;
  paid: number;
  remaining: number;
  status: 'paid' | 'grace' | 'overdue' | 'partial' | 'upcoming';
}

interface StudentOverrideMeta {
  installment_seq: number | null;
  custom_due_date: string | null;
  exempt_late_fee: boolean;
  exempt_hold: boolean;
  has_custom_schedule: boolean;
  custom_schedule: InstallmentConfig[] | null;
  notes: string | null;
}

interface StudentTrackerRow {
  student_id: number;
  name: string;
  college: string;
  level: string;
  email: string;
  is_sponsored: boolean;
  sponsor_name: string;
  currency: string;
  gross_tuition: number;
  discounts: number;
  net_tuition: number;
  other_fees: number;
  tuition_payments: number;
  last_payment_date: string | null;
  due_to_date: number;
  overdue_amount: number;
  grace_amount: number;
  prior_arrears: number;
  total_remaining: number;
  overall_status: 'paid' | 'grace' | 'overdue' | 'partial' | 'upcoming';
  pc_held: boolean;
  pc_hold_reason: string | null;
  pc_confirmed_at: string | null;
  powercampus_action: 'apply_hold' | 'remove_hold' | 'held' | 'clear';
  override: StudentOverrideMeta | null;
  installments: EvaluatedInstallment[];
}

interface TrackerKPIs {
  total_students: number;
  paid_count: number;
  grace_count: number;
  overdue_count: number;
  partial_count: number;
  upcoming_count: number;
  apply_hold_count: number;
  remove_hold_count: number;
  held_count: number;
  eligible_fees_count: number;
  net_tuition_egp: number;
  net_tuition_usd: number;
  collected_egp: number;
  collected_usd: number;
  overdue_egp: number;
  overdue_usd: number;
}

interface TrackerResponse {
  plan: PaymentPlanConfig;
  as_of_date: string;
  kpis: TrackerKPIs;
  students: StudentTrackerRow[];
  powercampus_queue: StudentTrackerRow[];
  total_matched: number;
}

interface FeeCandidate {
  student_id: number;
  student_name: string;
  college: string;
  installment_seq: number;
  installment_label: string;
  fee_kind: 'late_fee' | 'hold_fee';
  amount: number;
  currency: string;
  overdue_amount: number;
  due_date: string;
}

type PlanTab = 'queue' | 'tracker' | 'fees' | 'setup';

function fmtMoney(val: number, cur = 'EGP') {
  return `${cur} ${Number(val || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function toAyLabel(raw: string | number): string {
  const s = String(raw ?? '').trim();
  if (/^\d{4}$/.test(s)) return `${s}/${Number(s) + 1}`;
  return s;
}

function draftFromPlan(plan: PaymentPlanConfig): Omit<PaymentPlanConfig, 'id'> {
  return {
    name: plan.name,
    term: plan.term,
    academic_year: plan.academic_year,
    is_active: plan.is_active,
    tolerance_egp: plan.tolerance_egp,
    tolerance_usd: plan.tolerance_usd,
    late_fee_enabled: plan.late_fee_enabled,
    late_fee_type: plan.late_fee_type,
    late_fee_amount_egp: plan.late_fee_amount_egp,
    late_fee_amount_usd: plan.late_fee_amount_usd,
    late_fee_percent: plan.late_fee_percent,
    hold_enabled: plan.hold_enabled,
    hold_fee_enabled: plan.hold_fee_enabled,
    hold_fee_amount_egp: plan.hold_fee_amount_egp,
    hold_fee_amount_usd: plan.hold_fee_amount_usd,
    exclude_sponsored: plan.exclude_sponsored,
    include_prior_arrears: plan.include_prior_arrears,
    notes: plan.notes || '',
    installments: plan.installments.map((i) => ({ ...i })),
  };
}

function emptyDraftPlan(term: string, ay: string): Omit<PaymentPlanConfig, 'id'> {
  const today = new Date().toISOString().slice(0, 10);
  return {
    name: `${term} ${ay} Payment Plan`,
    term,
    academic_year: ay,
    is_active: true,
    tolerance_egp: 50,
    tolerance_usd: 5,
    late_fee_enabled: false,
    late_fee_type: 'fixed',
    late_fee_amount_egp: 500,
    late_fee_amount_usd: 25,
    late_fee_percent: 5,
    hold_enabled: true,
    hold_fee_enabled: false,
    hold_fee_amount_egp: 250,
    hold_fee_amount_usd: 15,
    exclude_sponsored: true,
    include_prior_arrears: true,
    notes: '',
    installments: [
      { seq: 1, label: 'Installment 1', percentage: 50, due_date: today, grace_days: 7 },
      { seq: 2, label: 'Installment 2', percentage: 50, due_date: today, grace_days: 7 },
    ],
  };
}

function downloadBlob(blobData: Blob, fallbackName: string) {
  const url = URL.createObjectURL(blobData);
  const a = document.createElement('a');
  a.href = url;
  a.download = fallbackName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function notifyAlarmsChanged() {
  window.dispatchEvent(new Event(PAYMENT_PLAN_ALARMS_EVENT));
}

export default function PaymentPlans() {
  const { lookups } = useLookups();
  const { toast, confirm } = useToast();
  const showToast = useCallback((msg: string, type: 'success' | 'error' | 'warning' | 'info' = 'info') => {
    toast[type](msg);
  }, [toast]);
  const canManage = isAccountantOrAdmin();
  const adminUser = isAdmin();

  const [workspace, setWorkspace] = useState(() => getActiveWorkspace());
  const [tab, setTab] = useState<PlanTab>('queue');
  const [plans, setPlans] = useState<PaymentPlanConfig[]>([]);
  const [selectedPlanId, setSelectedPlanId] = useState<number | null>(null);
  const [tracker, setTracker] = useState<TrackerResponse | null>(null);
  const [loadingPlans, setLoadingPlans] = useState(false);
  const [loadingTracker, setLoadingTracker] = useState(false);

  // Filters
  const [asOfDate, setAsOfDate] = useState<string>('');
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('ALL');
  const [holdActionFilter, setHoldActionFilter] = useState('ALL');
  const [collegeFilter, setCollegeFilter] = useState('ALL');
  const [levelFilter, setLevelFilter] = useState('ALL');
  const [currencyFilter, setCurrencyFilter] = useState('ALL');

  // Queue selections
  const [queueFilter, setQueueFilter] = useState<'ALL' | 'apply_hold' | 'remove_hold' | 'held'>('ALL');
  const [selectedQueueIds, setSelectedQueueIds] = useState<number[]>([]);
  const [pcBusy, setPcBusy] = useState(false);

  // Fee preview/apply
  const [includeLateFees, setIncludeLateFees] = useState(true);
  const [includeHoldFees, setIncludeHoldFees] = useState(true);
  const [feeEntryDate, setFeeEntryDate] = useState<string>(() => new Date().toISOString().slice(0, 10));
  const [feePreview, setFeePreview] = useState<{ count: number; totals_by_currency: Record<string, number>; items: FeeCandidate[] } | null>(null);
  const [selectedFeeKeys, setSelectedFeeKeys] = useState<number[]>([]);
  const [feeBusy, setFeeBusy] = useState(false);

  // Plan editor state
  const [editingPlanId, setEditingPlanId] = useState<number | 'new' | null>(null);
  const [draft, setDraft] = useState<Omit<PaymentPlanConfig, 'id'>>(() =>
    emptyDraftPlan(lookups.active_term || 'Fall', lookups.active_academic_year || currentAcademicYear())
  );
  const [newDraftOverrides, setNewDraftOverrides] = useState<{
    name?: string;
    term?: string;
    academic_year?: string;
  }>({});
  const [savingPlan, setSavingPlan] = useState(false);

  const isCreatingPlan = editingPlanId === 'new' || editingPlanId === null;
  const defaultTerm = lookups.active_term || 'Fall';
  const defaultAy = lookups.active_academic_year || currentAcademicYear();
  const effectiveTerm = isCreatingPlan ? (newDraftOverrides.term ?? defaultTerm) : draft.term;
  const effectiveAy = isCreatingPlan ? (newDraftOverrides.academic_year ?? defaultAy) : draft.academic_year;
  const effectiveName = isCreatingPlan
    ? (newDraftOverrides.name ?? `${effectiveTerm} ${effectiveAy} Payment Plan`)
    : draft.name;

  // Override modal state
  const [overrideStudent, setOverrideStudent] = useState<StudentTrackerRow | null>(null);
  const [ovSeq, setOvSeq] = useState<string>('');
  const [ovDueDate, setOvDueDate] = useState<string>('');
  const [ovExemptLate, setOvExemptLate] = useState(false);
  const [ovExemptHold, setOvExemptHold] = useState(false);
  const [ovNotes, setOvNotes] = useState('');
  const [ovUseCustomSchedule, setOvUseCustomSchedule] = useState(false);
  const [ovCustomSchedule, setOvCustomSchedule] = useState<InstallmentConfig[]>([]);
  const [ovBusy, setOvBusy] = useState(false);

  useEffect(() => {
    const onWsChange = () => setWorkspace(getActiveWorkspace());
    window.addEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
    return () => window.removeEventListener(WORKSPACE_CHANGE_EVENT, onWsChange);
  }, []);

  const fetchPlans = useCallback(async (preferPlanId?: number | null) => {
    setLoadingPlans(true);
    try {
      const res = await api.get<PaymentPlanConfig[]>('/api/payment-plans');
      const list = Array.isArray(res.data) ? res.data : [];
      setPlans(list);
      if (list.length === 0) {
        setSelectedPlanId(null);
        setTracker(null);
        setTab('setup');
        setEditingPlanId('new');
        setNewDraftOverrides({});
        setDraft(emptyDraftPlan(lookups.active_term || 'Fall', lookups.active_academic_year || currentAcademicYear()));
      } else {
        const activePeriodMatch = list.find(
          (p) => p.term === lookups.active_term && p.academic_year === lookups.active_academic_year
        );
        const targetId =
          preferPlanId && list.some((p) => p.id === preferPlanId)
            ? preferPlanId
            : selectedPlanId && list.some((p) => p.id === selectedPlanId)
              ? selectedPlanId
              : (activePeriodMatch?.id ?? list[0].id);
        setSelectedPlanId(targetId);
      }
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to load payment plans'), 'error');
    } finally {
      setLoadingPlans(false);
    }
  }, [lookups.active_academic_year, lookups.active_term, selectedPlanId, showToast]);

  const fetchTracker = useCallback(async (planId: number) => {
    setLoadingTracker(true);
    try {
      const params: Record<string, string> = {};
      if (asOfDate) params.as_of_date = asOfDate;
      if (search.trim()) params.search = search.trim();
      if (statusFilter !== 'ALL') params.status = statusFilter;
      if (holdActionFilter !== 'ALL') params.hold_action = holdActionFilter;
      if (collegeFilter !== 'ALL') params.college = collegeFilter;
      if (levelFilter !== 'ALL') params.level = levelFilter;
      if (currencyFilter !== 'ALL') params.currency = currencyFilter;
      const res = await api.get<TrackerResponse>(`/api/payment-plans/${planId}/tracker`, { params });
      setTracker(res.data);
      setSelectedQueueIds([]);
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to evaluate payment plan tracker'), 'error');
    } finally {
      setLoadingTracker(false);
    }
  }, [asOfDate, collegeFilter, currencyFilter, holdActionFilter, levelFilter, search, showToast, statusFilter]);

  useEffect(() => {
    void Promise.resolve().then(() => fetchPlans());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspace]);

  useEffect(() => {
    if (!selectedPlanId) return;
    void Promise.resolve().then(() => fetchTracker(selectedPlanId));
  }, [selectedPlanId, fetchTracker]);

  const activePlan = useMemo(
    () => plans.find((p) => p.id === selectedPlanId) || null,
    [plans, selectedPlanId]
  );

  const filteredQueue = useMemo(() => {
    const q = tracker?.powercampus_queue || [];
    if (queueFilter === 'ALL') return q;
    return q.filter((r) => r.powercampus_action === queueFilter);
  }, [queueFilter, tracker]);

  const pctTotal = useMemo(
    () => draft.installments.reduce((acc, i) => acc + Number(i.percentage || 0), 0),
    [draft.installments]
  );

  // Actions
  const handleStartNewPlan = () => {
    setEditingPlanId('new');
    setNewDraftOverrides({});
    setDraft(emptyDraftPlan(lookups.active_term || 'Fall', lookups.active_academic_year || currentAcademicYear()));
    setTab('setup');
  };

  const handleSavePlan = async () => {
    if (!canManage) return;
    if (Math.abs(pctTotal - 100) > 0.05) {
      showToast(`Installment percentages must sum to 100% (currently ${pctTotal.toFixed(2)}%).`, 'warning');
      return;
    }
    setSavingPlan(true);
    try {
      const payload = {
        ...draft,
        name: effectiveName,
        term: effectiveTerm,
        academic_year: effectiveAy,
        installments: draft.installments.map((i, idx) => ({
          seq: idx + 1,
          label: i.label.trim() || `Installment ${idx + 1}`,
          percentage: Number(i.percentage),
          due_date: i.due_date,
          grace_days: Number(i.grace_days || 0),
        })),
      };
      let saved: PaymentPlanConfig;
      if (editingPlanId === 'new' || editingPlanId === null) {
        const res = await api.post<PaymentPlanConfig>('/api/payment-plans', payload);
        saved = res.data;
        showToast(`Created payment plan "${saved.name}".`, 'success');
      } else {
        const res = await api.put<PaymentPlanConfig>(`/api/payment-plans/${editingPlanId}`, payload);
        saved = res.data;
        showToast(`Updated payment plan "${saved.name}".`, 'success');
      }
      setEditingPlanId(saved.id);
      await fetchPlans(saved.id);
      await fetchTracker(saved.id);
      notifyAlarmsChanged();
      setTab('tracker');
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to save payment plan'), 'error');
    } finally {
      setSavingPlan(false);
    }
  };

  const handleDeletePlan = async (planId: number) => {
    if (!adminUser) return;
    const ok = await confirm({
      title: 'Delete payment plan?',
      message: 'Delete this payment plan configuration and its overrides? Applied fee ledger transactions stay in Batch Management.',
      confirmLabel: 'Delete plan',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/payment-plans/${planId}`);
      showToast('Payment plan deleted.', 'success');
      setEditingPlanId(null);
      await fetchPlans(null);
      notifyAlarmsChanged();
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to delete payment plan'), 'error');
    }
  };

  const handleConfirmPowerCampus = async (action: 'apply_hold' | 'remove_hold', ids: number[]) => {
    if (!selectedPlanId || ids.length === 0) return;
    setPcBusy(true);
    try {
      await api.post(`/api/payment-plans/${selectedPlanId}/powercampus/confirm`, {
        action,
        student_ids: ids,
      });
      showToast(
        action === 'apply_hold'
          ? `Confirmed Financial Hold applied in PowerCampus for ${ids.length} student(s).`
          : `Confirmed Financial Hold removed in PowerCampus for ${ids.length} student(s).`,
        'success'
      );
      await fetchTracker(selectedPlanId);
      notifyAlarmsChanged();
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to update PowerCampus hold status'), 'error');
    } finally {
      setPcBusy(false);
    }
  };

  const handleExportTracker = async () => {
    if (!selectedPlanId || !activePlan) return;
    try {
      const params: Record<string, string> = {};
      if (asOfDate) params.as_of_date = asOfDate;
      if (search.trim()) params.search = search.trim();
      if (statusFilter !== 'ALL') params.status = statusFilter;
      if (holdActionFilter !== 'ALL') params.hold_action = holdActionFilter;
      if (collegeFilter !== 'ALL') params.college = collegeFilter;
      if (levelFilter !== 'ALL') params.level = levelFilter;
      if (currencyFilter !== 'ALL') params.currency = currencyFilter;
      const res = await api.get(`/api/payment-plans/${selectedPlanId}/export`, { params, responseType: 'blob' });
      downloadBlob(new Blob([res.data]), `PaymentPlan_${activePlan.term}_${activePlan.academic_year.replace('/', '-')}.xlsx`);
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Export failed'), 'error');
    }
  };

  const handleExportQueue = async () => {
    if (!selectedPlanId || !activePlan) return;
    try {
      const params: Record<string, string> = {};
      if (asOfDate) params.as_of_date = asOfDate;
      if (queueFilter !== 'ALL') params.action = queueFilter;
      const res = await api.get(`/api/payment-plans/${selectedPlanId}/powercampus/export`, { params, responseType: 'blob' });
      downloadBlob(new Blob([res.data]), `PowerCampus_Queue_${activePlan.term}_${activePlan.academic_year.replace('/', '-')}.xlsx`);
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Queue export failed'), 'error');
    }
  };

  const handlePreviewFees = async () => {
    if (!selectedPlanId) return;
    setFeeBusy(true);
    try {
      const res = await api.post(`/api/payment-plans/${selectedPlanId}/fees/preview`, {
        include_late_fees: includeLateFees,
        include_hold_fees: includeHoldFees,
        as_of_date: asOfDate || null,
      });
      setFeePreview(res.data);
      const sids = Array.from(new Set((res.data.items as FeeCandidate[]).map((i) => i.student_id)));
      setSelectedFeeKeys(sids);
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to preview fees'), 'error');
    } finally {
      setFeeBusy(false);
    }
  };

  const handleApplyFees = async () => {
    if (!selectedPlanId || !feePreview || selectedFeeKeys.length === 0) return;
    setFeeBusy(true);
    try {
      const res = await api.post<{ status: string; batch_id: string | null; count: number }>(
        `/api/payment-plans/${selectedPlanId}/fees/apply`,
        {
          student_ids: selectedFeeKeys,
          include_late_fees: includeLateFees,
          include_hold_fees: includeHoldFees,
          entry_date: feeEntryDate || null,
          as_of_date: asOfDate || null,
        }
      );
      if (res.data.count > 0) {
        showToast(`Posted ${res.data.count} fee(s) in Batch ${res.data.batch_id}. Reversible from Batch Management.`, 'success');
      } else {
        showToast('No new eligible fees remained to post.', 'info');
      }
      setFeePreview(null);
      await fetchTracker(selectedPlanId);
      notifyAlarmsChanged();
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to apply fees'), 'error');
    } finally {
      setFeeBusy(false);
    }
  };

  const openOverrideModal = (row: StudentTrackerRow) => {
    setOverrideStudent(row);
    setOvSeq(row.override?.installment_seq ? String(row.override.installment_seq) : '');
    setOvDueDate(row.override?.custom_due_date || '');
    setOvExemptLate(Boolean(row.override?.exempt_late_fee));
    setOvExemptHold(Boolean(row.override?.exempt_hold));
    setOvNotes(row.override?.notes || '');
    const hasCustom = Boolean(row.override?.custom_schedule?.length);
    setOvUseCustomSchedule(hasCustom);
    setOvCustomSchedule(
      hasCustom
        ? row.override!.custom_schedule!.map((i) => ({ ...i }))
        : row.installments.map((i) => ({
            seq: i.seq,
            label: i.label,
            percentage: i.percentage,
            due_date: i.due_date,
            grace_days: i.grace_days,
          }))
    );
  };

  const ovCustomPctTotal = useMemo(
    () => ovCustomSchedule.reduce((acc, i) => acc + Number(i.percentage || 0), 0),
    [ovCustomSchedule]
  );

  const handleSaveOverride = async () => {
    if (!selectedPlanId || !overrideStudent) return;
    if (ovUseCustomSchedule && Math.abs(ovCustomPctTotal - 100) > 0.05) {
      showToast(`Custom installment split must sum to 100% (currently ${ovCustomPctTotal.toFixed(2)}%).`, 'warning');
      return;
    }
    setOvBusy(true);
    try {
      await api.put(`/api/payment-plans/${selectedPlanId}/overrides/${overrideStudent.student_id}`, {
        installment_seq: ovUseCustomSchedule ? null : ovSeq ? Number(ovSeq) : null,
        custom_due_date: ovUseCustomSchedule ? null : ovDueDate || null,
        exempt_late_fee: ovExemptLate,
        exempt_hold: ovExemptHold,
        custom_schedule: ovUseCustomSchedule
          ? ovCustomSchedule.map((i, idx) => ({
              seq: idx + 1,
              label: i.label.trim() || `Installment ${idx + 1}`,
              percentage: Number(i.percentage),
              due_date: i.due_date,
              grace_days: Number(i.grace_days || 0),
            }))
          : null,
        notes: ovNotes || null,
      });
      showToast(`Saved exception/extension for ${overrideStudent.student_id}.`, 'success');
      setOverrideStudent(null);
      await fetchTracker(selectedPlanId);
      notifyAlarmsChanged();
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to save override'), 'error');
    } finally {
      setOvBusy(false);
    }
  };

  const handleClearOverride = async () => {
    if (!selectedPlanId || !overrideStudent) return;
    setOvBusy(true);
    try {
      await api.delete(`/api/payment-plans/${selectedPlanId}/overrides/${overrideStudent.student_id}`);
      showToast(`Removed exception for ${overrideStudent.student_id}.`, 'success');
      setOverrideStudent(null);
      await fetchTracker(selectedPlanId);
      notifyAlarmsChanged();
    } catch (err) {
      showToast(getApiErrorMessage(err, 'Failed to remove override'), 'error');
    } finally {
      setOvBusy(false);
    }
  };

  const kpis = tracker?.kpis;

  return (
    <div className="page-container pp-page">
      <PageHeader
        title="Payment Plans & Financial Holds"
        subtitle="Configure semester installment schedules (net tuition), assess late & hold fees, and manage PowerCampus financial hold alarms."
        actions={
          <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
            {selectedPlanId && (
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => void fetchTracker(selectedPlanId)}
                disabled={loadingTracker}
              >
                <RefreshCw size={15} />
                Refresh
              </button>
            )}
            {canManage && (
              <button type="button" className="btn btn-primary" onClick={handleStartNewPlan}>
                <Plus size={15} />
                New Semester Plan
              </button>
            )}
          </div>
        }
      />

      {/* Plan Selector Bar */}
      <div className="card pp-plan-bar">
        <div className="pp-plan-selector">
          <CalendarClock size={18} style={{ color: 'var(--primary)' }} />
          <label htmlFor="pp-plan-select" style={{ fontWeight: 600, fontSize: '0.84rem' }}>
            Semester Plan:
          </label>
          <select
            id="pp-plan-select"
            className="form-control"
            value={selectedPlanId ?? ''}
            disabled={loadingPlans || plans.length === 0}
            onChange={(e) => {
              const id = Number(e.target.value);
              setSelectedPlanId(id);
              setEditingPlanId(null);
              setFeePreview(null);
            }}
          >
            {plans.length === 0 && <option value="">No plans configured yet</option>}
            {plans.map((p) => (
              <option key={p.id} value={p.id}>
                {p.term} {p.academic_year} — {p.name} ({p.installments.length} inst.)
              </option>
            ))}
          </select>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
          <label style={{ fontSize: '0.78rem', color: 'var(--text-muted)' }} htmlFor="pp-as-of">
            Evaluate as of:
          </label>
          <input
            id="pp-as-of"
            type="date"
            className="form-control"
            style={{ width: '150px' }}
            value={asOfDate}
            onChange={(e) => setAsOfDate(e.target.value)}
            title="Leave empty for today's date"
          />
          {asOfDate && (
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => setAsOfDate('')}>
              Today
            </button>
          )}
        </div>
      </div>

      {/* KPI Strip */}
      {kpis && (
        <div className="pp-kpi-grid">
          <div className="pp-kpi-card">
            <span className="pp-kpi-label">Apply Hold Alarm</span>
            <span className="pp-kpi-val" style={{ color: kpis.apply_hold_count > 0 ? 'var(--danger)' : 'var(--text-primary)' }}>
              {kpis.apply_hold_count}
            </span>
            <span className="pp-kpi-sub">Needs hold on PowerCampus</span>
          </div>
          <div className="pp-kpi-card">
            <span className="pp-kpi-label">Remove Hold Alarm</span>
            <span className="pp-kpi-val" style={{ color: kpis.remove_hold_count > 0 ? 'var(--success)' : 'var(--text-primary)' }}>
              {kpis.remove_hold_count}
            </span>
            <span className="pp-kpi-sub">Paid — release on PowerCampus</span>
          </div>
          <div className="pp-kpi-card">
            <span className="pp-kpi-label">Currently Held</span>
            <span className="pp-kpi-val">{kpis.held_count}</span>
            <span className="pp-kpi-sub">Overdue ({kpis.overdue_count}) · Grace ({kpis.grace_count})</span>
          </div>
          <div className="pp-kpi-card">
            <span className="pp-kpi-label">Eligible Unposted Fees</span>
            <span className="pp-kpi-val" style={{ color: kpis.eligible_fees_count > 0 ? 'var(--warning)' : 'var(--text-primary)' }}>
              {kpis.eligible_fees_count}
            </span>
            <span className="pp-kpi-sub">Late / Hold fees ready to preview</span>
          </div>
          <div className="pp-kpi-card">
            <span className="pp-kpi-label">Overdue Tuition</span>
            <span className="pp-kpi-val" style={{ fontSize: '1.02rem' }}>
              {fmtMoney(kpis.overdue_egp, 'EGP')}
            </span>
            <span className="pp-kpi-sub">
              {kpis.overdue_usd > 0 ? `+ ${fmtMoney(kpis.overdue_usd, 'USD')}` : `${kpis.paid_count}/${kpis.total_students} paid in full`}
            </span>
          </div>
        </div>
      )}

      {/* Navigation Tabs */}
      <div className="pp-tabs" role="tablist">
        <button
          type="button"
          className={`pp-tab-btn ${tab === 'queue' ? 'active' : ''}`}
          onClick={() => setTab('queue')}
          disabled={!selectedPlanId}
        >
          <Bell size={15} />
          PowerCampus Hold Queue
          {kpis && kpis.apply_hold_count > 0 && (
            <span className="pp-count-pill pp-count-pill--danger" title="Apply Hold alarms">
              +{kpis.apply_hold_count}
            </span>
          )}
          {kpis && kpis.remove_hold_count > 0 && (
            <span className="pp-count-pill pp-count-pill--success" title="Remove Hold alarms">
              -{kpis.remove_hold_count}
            </span>
          )}
        </button>

        <button
          type="button"
          className={`pp-tab-btn ${tab === 'tracker' ? 'active' : ''}`}
          onClick={() => setTab('tracker')}
          disabled={!selectedPlanId}
        >
          <Users size={15} />
          Student Collection Tracker
        </button>

        {canManage && (
          <button
            type="button"
            className={`pp-tab-btn ${tab === 'fees' ? 'active' : ''}`}
            onClick={() => setTab('fees')}
            disabled={!selectedPlanId}
          >
            <AlertTriangle size={15} />
            Late & Hold Fees
            {kpis && kpis.eligible_fees_count > 0 && (
              <span className="pp-count-pill pp-count-pill--warning">{kpis.eligible_fees_count}</span>
            )}
          </button>
        )}

        <button
          type="button"
          className={`pp-tab-btn ${tab === 'setup' ? 'active' : ''}`}
          onClick={() => {
            if (activePlan) {
              setEditingPlanId(activePlan.id);
              setDraft(draftFromPlan(activePlan));
            } else {
              setEditingPlanId('new');
              setNewDraftOverrides({});
              setDraft(emptyDraftPlan(lookups.active_term || 'Fall', lookups.active_academic_year || currentAcademicYear()));
            }
            setTab('setup');
          }}
        >
          <SlidersHorizontal size={15} />
          Plan Setup
        </button>
      </div>

      {/* TAB 1: PowerCampus Queue */}
      {tab === 'queue' && tracker && (
        <div className="card" style={{ padding: '1rem' }}>
          <div className="pp-queue-banner">
            <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', alignItems: 'center' }}>
              {(['ALL', 'apply_hold', 'remove_hold', 'held'] as const).map((f) => (
                <button
                  key={f}
                  type="button"
                  className={`btn btn-sm ${queueFilter === f ? 'btn-primary' : 'btn-secondary'}`}
                  onClick={() => {
                    setQueueFilter(f);
                    setSelectedQueueIds([]);
                  }}
                >
                  {f === 'ALL'
                    ? `All Queue (${tracker.powercampus_queue.length})`
                    : f === 'apply_hold'
                      ? `Apply Hold (${tracker.kpis.apply_hold_count})`
                      : f === 'remove_hold'
                        ? `Remove Hold (${tracker.kpis.remove_hold_count})`
                        : `Held & Overdue (${tracker.kpis.held_count})`}
                </button>
              ))}
            </div>

            <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
              <button type="button" className="btn btn-secondary btn-sm" onClick={handleExportQueue}>
                <Download size={14} />
                Export Queue Excel
              </button>
              {canManage && selectedQueueIds.length > 0 && (
                <>
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    disabled={pcBusy}
                    onClick={() => void handleConfirmPowerCampus('apply_hold', selectedQueueIds)}
                  >
                    <Lock size={14} />
                    Confirm Hold Applied ({selectedQueueIds.length})
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={pcBusy}
                    onClick={() => void handleConfirmPowerCampus('remove_hold', selectedQueueIds)}
                  >
                    <Unlock size={14} />
                    Confirm Hold Removed ({selectedQueueIds.length})
                  </button>
                </>
              )}
            </div>
          </div>

          <div className="table-responsive">
            <table className="data-table">
              <thead>
                <tr>
                  {canManage && (
                    <th style={{ width: '36px' }}>
                      <input
                        type="checkbox"
                        aria-label="Select all queue students"
                        checked={filteredQueue.length > 0 && selectedQueueIds.length === filteredQueue.length}
                        onChange={(e) =>
                          setSelectedQueueIds(e.target.checked ? filteredQueue.map((r) => r.student_id) : [])
                        }
                      />
                    </th>
                  )}
                  <th>Alarm / Action</th>
                  <th>Student</th>
                  <th>College</th>
                  <th>Overdue</th>
                  <th>Prior Arrears</th>
                  <th>Tuition Paid</th>
                  <th>Last Payment</th>
                  {canManage && <th>Confirm in PowerCampus</th>}
                </tr>
              </thead>
              <tbody>
                {filteredQueue.length === 0 && (
                  <tr>
                    <td colSpan={canManage ? 9 : 7} style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-muted)' }}>
                      <CheckCircle2 size={20} style={{ verticalAlign: 'middle', marginRight: '0.4rem', color: 'var(--success)' }} />
                      All students are aligned — no pending PowerCampus Hold or Release alarms.
                    </td>
                  </tr>
                )}
                {filteredQueue.map((r) => (
                  <tr key={r.student_id}>
                    {canManage && (
                      <td>
                        <input
                          type="checkbox"
                          checked={selectedQueueIds.includes(r.student_id)}
                          onChange={(e) =>
                            setSelectedQueueIds((prev) =>
                              e.target.checked ? [...prev, r.student_id] : prev.filter((id) => id !== r.student_id)
                            )
                          }
                        />
                      </td>
                    )}
                    <td>
                      {r.powercampus_action === 'apply_hold' && (
                        <span className="pp-badge pp-badge--danger">APPLY HOLD</span>
                      )}
                      {r.powercampus_action === 'remove_hold' && (
                        <span className="pp-badge pp-badge--success">REMOVE HOLD</span>
                      )}
                      {r.powercampus_action === 'held' && (
                        <span className="pp-badge pp-badge--warning">HELD IN POWERCAMPUS</span>
                      )}
                    </td>
                    <td>
                      <div style={{ fontWeight: 600 }}>{r.student_id} — {r.name}</div>
                      {r.override?.notes && (
                        <div style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>Note: {r.override.notes}</div>
                      )}
                    </td>
                    <td>{r.college}</td>
                    <td style={{ fontWeight: 600 }}>{fmtMoney(r.overdue_amount, r.currency)}</td>
                    <td>{r.prior_arrears > 0 ? fmtMoney(r.prior_arrears, r.currency) : '—'}</td>
                    <td>{fmtMoney(r.tuition_payments, r.currency)}</td>
                    <td>{r.last_payment_date || '—'}</td>
                    {canManage && (
                      <td>
                        {r.powercampus_action === 'apply_hold' && (
                          <button
                            type="button"
                            className="btn btn-danger btn-sm"
                            disabled={pcBusy}
                            onClick={() => void handleConfirmPowerCampus('apply_hold', [r.student_id])}
                          >
                            Mark Hold Applied
                          </button>
                        )}
                        {r.powercampus_action === 'remove_hold' && (
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            disabled={pcBusy}
                            onClick={() => void handleConfirmPowerCampus('remove_hold', [r.student_id])}
                          >
                            Mark Hold Removed
                          </button>
                        )}
                        {r.powercampus_action === 'held' && (
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() => openOverrideModal(r)}
                          >
                            Extend / Override
                          </button>
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 2: Student Collection Tracker */}
      {tab === 'tracker' && tracker && (
        <div className="card" style={{ padding: '1rem' }}>
          <div className="pp-filter-row">
            <input
              type="text"
              className="form-control"
              placeholder="Search ID, name, college..."
              style={{ maxWidth: '220px' }}
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <select className="form-control" style={{ maxWidth: '150px' }} value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
              <option value="ALL">All Statuses</option>
              <option value="overdue">Overdue</option>
              <option value="grace">Grace Period</option>
              <option value="partial">Partial</option>
              <option value="upcoming">Upcoming</option>
              <option value="paid">Paid</option>
            </select>
            <select className="form-control" style={{ maxWidth: '170px' }} value={holdActionFilter} onChange={(e) => setHoldActionFilter(e.target.value)}>
              <option value="ALL">All Hold States</option>
              <option value="apply_hold">Apply Hold Alarm</option>
              <option value="remove_hold">Remove Hold Alarm</option>
              <option value="held">Held in PowerCampus</option>
              <option value="clear">Clear</option>
            </select>
            <select className="form-control" style={{ maxWidth: '150px' }} value={collegeFilter} onChange={(e) => setCollegeFilter(e.target.value)}>
              <option value="ALL">All Colleges</option>
              {lookups.colleges.map((c) => (
                <option key={c} value={c}>{c}</option>
              ))}
            </select>
            <select className="form-control" style={{ maxWidth: '130px' }} value={levelFilter} onChange={(e) => setLevelFilter(e.target.value)}>
              <option value="ALL">All Levels</option>
              {lookups.levels.map((l) => (
                <option key={l} value={l}>{l}</option>
              ))}
            </select>
            <select className="form-control" style={{ maxWidth: '115px' }} value={currencyFilter} onChange={(e) => setCurrencyFilter(e.target.value)}>
              <option value="ALL">EGP + USD</option>
              <option value="EGP">EGP</option>
              <option value="USD">USD</option>
            </select>
            <button type="button" className="btn btn-secondary" onClick={handleExportTracker}>
              <Download size={15} />
              Export Excel
            </button>
          </div>

          <div className="table-responsive">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Student</th>
                  <th>College</th>
                  <th>Net Tuition</th>
                  <th>Tuition Paid</th>
                  <th>Installment Progress</th>
                  <th>Overdue</th>
                  <th>Status</th>
                  <th>PowerCampus</th>
                  {canManage && <th>Override</th>}
                </tr>
              </thead>
              <tbody>
                {tracker.students.length === 0 && (
                  <tr>
                    <td colSpan={canManage ? 9 : 8} style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-muted)' }}>
                      No students match the selected filters for {tracker.plan.term} {tracker.plan.academic_year}.
                    </td>
                  </tr>
                )}
                {tracker.students.map((r) => (
                  <tr key={r.student_id}>
                    <td>
                      <div style={{ fontWeight: 600 }}>{r.student_id} — {r.name}</div>
                      <div style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>
                        {r.level}
                        {r.is_sponsored ? ` · Sponsored (${r.sponsor_name || 'Yes'})` : ''}
                        {r.prior_arrears > 0 ? ` · Prior Arrears: ${fmtMoney(r.prior_arrears, r.currency)}` : ''}
                      </div>
                    </td>
                    <td>{r.college}</td>
                    <td>{fmtMoney(r.net_tuition, r.currency)}</td>
                    <td>{fmtMoney(r.tuition_payments, r.currency)}</td>
                    <td>
                      <div className="pp-inst-grid">
                        {r.installments.map((ir) => (
                          <span
                            key={ir.seq}
                            className={`pp-inst-chip pp-inst-chip--${ir.status}`}
                            title={`${ir.label}: ${fmtMoney(ir.paid, r.currency)} / ${fmtMoney(ir.target, r.currency)} (Due ${ir.due_date}, Grace until ${ir.effective_deadline})`}
                          >
                            #{ir.seq} {ir.status.toUpperCase()} ({fmtMoney(ir.remaining, r.currency)} left)
                          </span>
                        ))}
                      </div>
                    </td>
                    <td style={{ fontWeight: 600, color: r.overdue_amount > 0 ? 'var(--danger)' : 'var(--text-primary)' }}>
                      {fmtMoney(r.overdue_amount, r.currency)}
                    </td>
                    <td>
                      <span
                        className={`pp-badge ${
                          r.overall_status === 'paid'
                            ? 'pp-badge--success'
                            : r.overall_status === 'overdue'
                              ? 'pp-badge--danger'
                              : r.overall_status === 'upcoming'
                                ? 'pp-badge--muted'
                                : 'pp-badge--warning'
                        }`}
                      >
                        {r.overall_status.toUpperCase()}
                      </span>
                    </td>
                    <td>
                      {r.powercampus_action === 'apply_hold' && <span className="pp-badge pp-badge--danger">APPLY HOLD</span>}
                      {r.powercampus_action === 'remove_hold' && <span className="pp-badge pp-badge--success">REMOVE HOLD</span>}
                      {r.powercampus_action === 'held' && <span className="pp-badge pp-badge--warning">HELD</span>}
                      {r.powercampus_action === 'clear' && <span className="pp-badge pp-badge--muted">CLEAR</span>}
                    </td>
                    {canManage && (
                      <td>
                        <button type="button" className="btn btn-secondary btn-sm" onClick={() => openOverrideModal(r)}>
                          {r.override ? 'Edit Override' : 'Extend'}
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 3: Late & Hold Fees */}
      {tab === 'fees' && canManage && tracker && (
        <div className="card" style={{ padding: '1rem', display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
          <div className="pp-filter-row" style={{ marginBottom: 0 }}>
            <label className="pp-switch-row">
              <input type="checkbox" checked={includeLateFees} onChange={(e) => setIncludeLateFees(e.target.checked)} />
              Include Late Fees
            </label>
            <label className="pp-switch-row">
              <input type="checkbox" checked={includeHoldFees} onChange={(e) => setIncludeHoldFees(e.target.checked)} />
              Include Hold Fees
            </label>
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
              <label htmlFor="pp-fee-date" style={{ fontSize: '0.78rem', fontWeight: 600 }}>Entry Date:</label>
              <input
                id="pp-fee-date"
                type="date"
                className="form-control"
                style={{ width: '150px' }}
                value={feeEntryDate}
                onChange={(e) => setFeeEntryDate(e.target.value)}
              />
            </div>
            <button type="button" className="btn btn-secondary" disabled={feeBusy} onClick={() => void handlePreviewFees()}>
              Preview Eligible Fees
            </button>
            {feePreview && feePreview.count > 0 && (
              <button
                type="button"
                className="btn btn-primary"
                disabled={feeBusy || selectedFeeKeys.length === 0}
                onClick={() => void handleApplyFees()}
              >
                Post Fees for {selectedFeeKeys.length} Student(s)
              </button>
            )}
          </div>

          {feePreview ? (
            <>
              <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                Found <strong>{feePreview.count}</strong> unposted fee(s):{' '}
                {Object.entries(feePreview.totals_by_currency).map(([cur, amt]) => fmtMoney(amt, cur)).join(' + ') || '0.00'}.
                Already-applied fees for the same installment are automatically skipped (and freed if you delete the batch in Batch Management).
              </div>
              <div className="table-responsive">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th style={{ width: '36px' }}>Apply</th>
                      <th>Student</th>
                      <th>Installment</th>
                      <th>Fee Type</th>
                      <th>Overdue Amount</th>
                      <th>Fee Amount</th>
                    </tr>
                  </thead>
                  <tbody>
                    {feePreview.items.length === 0 && (
                      <tr>
                        <td colSpan={6} style={{ textAlign: 'center', padding: '1.5rem', color: 'var(--text-muted)' }}>
                          No new eligible late fees or hold fees to apply right now.
                        </td>
                      </tr>
                    )}
                    {feePreview.items.map((item, idx) => (
                      <tr key={`${item.student_id}-${item.installment_seq}-${item.fee_kind}-${idx}`}>
                        <td>
                          <input
                            type="checkbox"
                            checked={selectedFeeKeys.includes(item.student_id)}
                            onChange={(e) =>
                              setSelectedFeeKeys((prev) =>
                                e.target.checked
                                  ? Array.from(new Set([...prev, item.student_id]))
                                  : prev.filter((id) => id !== item.student_id)
                              )
                            }
                          />
                        </td>
                        <td>{item.student_id} — {item.student_name}</td>
                        <td>#{item.installment_seq} {item.installment_label} (Due {item.due_date})</td>
                        <td>
                          <span className={`pp-badge ${item.fee_kind === 'late_fee' ? 'pp-badge--warning' : 'pp-badge--danger'}`}>
                            {item.fee_kind === 'late_fee' ? 'LATE FEE' : 'HOLD FEE'}
                          </span>
                        </td>
                        <td>{fmtMoney(item.overdue_amount, item.currency)}</td>
                        <td style={{ fontWeight: 700 }}>{fmtMoney(item.amount, item.currency)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          ) : (
            <p style={{ color: 'var(--text-muted)', fontSize: '0.84rem', margin: 0 }}>
              Click <strong>Preview Eligible Fees</strong> to inspect every overdue student/installment eligible for Late Fees or Hold Fees before posting a reversible <code>PP-FEE-...</code> batch.
            </p>
          )}
        </div>
      )}

      {/* TAB 4: Plan Setup */}
      {tab === 'setup' && (
        <div className="card" style={{ padding: '1.1rem', display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.5rem' }}>
            <h3 style={{ margin: 0, fontSize: '1rem' }}>
              {editingPlanId === 'new' ? 'Create Semester Payment Plan' : `Edit Plan — ${draft.term} ${draft.academic_year}`}
            </h3>
            {adminUser && editingPlanId && editingPlanId !== 'new' && (
              <button
                type="button"
                className="btn btn-danger btn-sm"
                onClick={() => void handleDeletePlan(editingPlanId)}
              >
                <Trash2 size={14} />
                Delete Plan
              </button>
            )}
          </div>

          <div className="pp-setup-grid">
            <div className="pp-field">
              <label htmlFor="pp-name">Plan Name</label>
              <input
                id="pp-name"
                type="text"
                className="form-control"
                value={effectiveName}
                disabled={!canManage}
                onChange={(e) => {
                  const val = e.target.value;
                  if (isCreatingPlan) setNewDraftOverrides((prev) => ({ ...prev, name: val }));
                  else setDraft({ ...draft, name: val });
                }}
              />
            </div>

            <div className="pp-field">
              <label htmlFor="pp-term">Term</label>
              <select
                id="pp-term"
                className="form-control"
                value={effectiveTerm}
                disabled={!canManage}
                onChange={(e) => {
                  const val = e.target.value;
                  if (isCreatingPlan) setNewDraftOverrides((prev) => ({ ...prev, term: val }));
                  else setDraft({ ...draft, term: val });
                }}
              >
                {(lookups.terms.length ? lookups.terms : ['Fall', 'Spring', 'Summer']).map((t) => (
                  <option key={t} value={t}>{t}</option>
                ))}
              </select>
            </div>

            <div className="pp-field">
              <label htmlFor="pp-ay">Academic Year</label>
              <select
                id="pp-ay"
                className="form-control"
                value={effectiveAy}
                disabled={!canManage}
                onChange={(e) => {
                  const val = e.target.value;
                  if (isCreatingPlan) setNewDraftOverrides((prev) => ({ ...prev, academic_year: val }));
                  else setDraft({ ...draft, academic_year: val });
                }}
              >
                {Array.from(
                  new Set(
                    [effectiveAy, lookups.active_academic_year, ...(lookups.years || []).map(toAyLabel)].filter(Boolean)
                  )
                ).map((y) => (
                  <option key={y} value={y}>{y}</option>
                ))}
              </select>
            </div>

            <div className="pp-field">
              <label htmlFor="pp-tol-egp">Tolerance (EGP / USD)</label>
              <div style={{ display: 'flex', gap: '0.4rem' }}>
                <input
                  id="pp-tol-egp"
                  type="number"
                  min={0}
                  step="1"
                  className="form-control"
                  value={draft.tolerance_egp}
                  disabled={!canManage}
                  onChange={(e) => setDraft({ ...draft, tolerance_egp: Number(e.target.value) })}
                  title="EGP tolerance"
                />
                <input
                  type="number"
                  min={0}
                  step="0.5"
                  className="form-control"
                  value={draft.tolerance_usd}
                  disabled={!canManage}
                  onChange={(e) => setDraft({ ...draft, tolerance_usd: Number(e.target.value) })}
                  title="USD tolerance"
                />
              </div>
            </div>
          </div>

          {/* Rules & Fees Section */}
          <div className="pp-setup-grid">
            <label className="pp-switch-row">
              <input type="checkbox" checked={draft.is_active} disabled={!canManage} onChange={(e) => setDraft({ ...draft, is_active: e.target.checked })} />
              Active Plan (show alarms)
            </label>
            <label className="pp-switch-row">
              <input type="checkbox" checked={draft.exclude_sponsored} disabled={!canManage} onChange={(e) => setDraft({ ...draft, exclude_sponsored: e.target.checked })} />
              Exclude Sponsored Students
            </label>
            <label className="pp-switch-row">
              <input type="checkbox" checked={draft.include_prior_arrears} disabled={!canManage} onChange={(e) => setDraft({ ...draft, include_prior_arrears: e.target.checked })} />
              Flag Prior-Semester Arrears
            </label>
            <label className="pp-switch-row">
              <input
                type="checkbox"
                checked={draft.hold_enabled}
                disabled={!canManage}
                onChange={(e) => setDraft({ ...draft, hold_enabled: e.target.checked, hold_fee_enabled: e.target.checked ? draft.hold_fee_enabled : false })}
              />
              Enable PowerCampus Financial Hold
            </label>
          </div>

          <div className="pp-setup-grid">
            <div className="pp-field">
              <label className="pp-switch-row">
                <input type="checkbox" checked={draft.late_fee_enabled} disabled={!canManage} onChange={(e) => setDraft({ ...draft, late_fee_enabled: e.target.checked })} />
                Apply Late Fee for Missed Installments
              </label>
              {draft.late_fee_enabled && (
                <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginTop: '0.4rem' }}>
                  <select
                    className="form-control"
                    style={{ maxWidth: '130px' }}
                    value={draft.late_fee_type}
                    disabled={!canManage}
                    onChange={(e) => setDraft({ ...draft, late_fee_type: e.target.value as 'fixed' | 'percent' })}
                  >
                    <option value="fixed">Fixed Amount</option>
                    <option value="percent">% of Overdue</option>
                  </select>
                  {draft.late_fee_type === 'fixed' ? (
                    <>
                      <input
                        type="number"
                        min={0}
                        className="form-control"
                        style={{ maxWidth: '115px' }}
                        placeholder="EGP"
                        value={draft.late_fee_amount_egp}
                        disabled={!canManage}
                        onChange={(e) => setDraft({ ...draft, late_fee_amount_egp: Number(e.target.value) })}
                        title="Late Fee (EGP)"
                      />
                      <input
                        type="number"
                        min={0}
                        className="form-control"
                        style={{ maxWidth: '115px' }}
                        placeholder="USD"
                        value={draft.late_fee_amount_usd}
                        disabled={!canManage}
                        onChange={(e) => setDraft({ ...draft, late_fee_amount_usd: Number(e.target.value) })}
                        title="Late Fee (USD)"
                      />
                    </>
                  ) : (
                    <input
                      type="number"
                      min={0}
                      max={100}
                      step="0.5"
                      className="form-control"
                      style={{ maxWidth: '120px' }}
                      placeholder="%"
                      value={draft.late_fee_percent}
                      disabled={!canManage}
                      onChange={(e) => setDraft({ ...draft, late_fee_percent: Number(e.target.value) })}
                    />
                  )}
                </div>
              )}
            </div>

            <div className="pp-field">
              <label className="pp-switch-row">
                <input
                  type="checkbox"
                  checked={draft.hold_fee_enabled}
                  disabled={!canManage || !draft.hold_enabled}
                  onChange={(e) => setDraft({ ...draft, hold_fee_enabled: e.target.checked })}
                />
                Apply Financial Hold Fee (Optional)
              </label>
              {draft.hold_enabled && draft.hold_fee_enabled && (
                <div style={{ display: 'flex', gap: '0.4rem', marginTop: '0.4rem' }}>
                  <input
                    type="number"
                    min={0}
                    className="form-control"
                    style={{ maxWidth: '125px' }}
                    placeholder="Hold EGP"
                    value={draft.hold_fee_amount_egp}
                    disabled={!canManage}
                    onChange={(e) => setDraft({ ...draft, hold_fee_amount_egp: Number(e.target.value) })}
                    title="Hold Fee (EGP)"
                  />
                  <input
                    type="number"
                    min={0}
                    className="form-control"
                    style={{ maxWidth: '125px' }}
                    placeholder="Hold USD"
                    value={draft.hold_fee_amount_usd}
                    disabled={!canManage}
                    onChange={(e) => setDraft({ ...draft, hold_fee_amount_usd: Number(e.target.value) })}
                    title="Hold Fee (USD)"
                  />
                </div>
              )}
            </div>
          </div>

          {/* Installments Editor */}
          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.4rem' }}>
              <span style={{ fontWeight: 600, fontSize: '0.86rem' }}>
                Installments Schedule — Total:{' '}
                <strong style={{ color: Math.abs(pctTotal - 100) <= 0.05 ? 'var(--success)' : 'var(--danger)' }}>
                  {pctTotal.toFixed(2)}%
                </strong>
              </span>
              {canManage && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => {
                    const lastDate = draft.installments[draft.installments.length - 1]?.due_date || new Date().toISOString().slice(0, 10);
                    setDraft({
                      ...draft,
                      installments: [
                        ...draft.installments,
                        {
                          seq: draft.installments.length + 1,
                          label: `Installment ${draft.installments.length + 1}`,
                          percentage: Math.max(0, Number((100 - pctTotal).toFixed(2))),
                          due_date: lastDate,
                          grace_days: 7,
                        },
                      ],
                    });
                  }}
                >
                  <Plus size={14} />
                  Add Installment
                </button>
              )}
            </div>

            <div className="pp-inst-editor">
              <div className="pp-inst-row pp-inst-header">
                <span>#</span>
                <span>Installment Label</span>
                <span>Split %</span>
                <span>Due Date</span>
                <span>Grace Days</span>
                <span />
              </div>
              {draft.installments.map((inst, idx) => (
                <div className="pp-inst-row" key={idx}>
                  <span style={{ fontWeight: 700, fontSize: '0.82rem', color: 'var(--text-muted)' }}>#{idx + 1}</span>
                  <input
                    type="text"
                    className="form-control"
                    placeholder="Label"
                    value={inst.label}
                    disabled={!canManage}
                    onChange={(e) => {
                      const next = [...draft.installments];
                      next[idx] = { ...next[idx], label: e.target.value };
                      setDraft({ ...draft, installments: next });
                    }}
                  />
                  <input
                    type="number"
                    min={0.01}
                    max={100}
                    step="0.01"
                    className="form-control"
                    title="Split %"
                    value={inst.percentage}
                    disabled={!canManage}
                    onChange={(e) => {
                      const next = [...draft.installments];
                      next[idx] = { ...next[idx], percentage: Number(e.target.value) };
                      setDraft({ ...draft, installments: next });
                    }}
                  />
                  <input
                    type="date"
                    className="form-control"
                    title="Due Date"
                    value={inst.due_date}
                    disabled={!canManage}
                    onChange={(e) => {
                      const next = [...draft.installments];
                      next[idx] = { ...next[idx], due_date: e.target.value };
                      setDraft({ ...draft, installments: next });
                    }}
                  />
                  <input
                    type="number"
                    min={0}
                    max={365}
                    className="form-control"
                    title="Grace Days"
                    placeholder="Grace"
                    value={inst.grace_days}
                    disabled={!canManage}
                    onChange={(e) => {
                      const next = [...draft.installments];
                      next[idx] = { ...next[idx], grace_days: Number(e.target.value) };
                      setDraft({ ...draft, installments: next });
                    }}
                  />
                  {canManage && draft.installments.length > 1 && (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      title="Remove installment"
                      onClick={() =>
                        setDraft({
                          ...draft,
                          installments: draft.installments.filter((_, j) => j !== idx).map((x, j) => ({ ...x, seq: j + 1 })),
                        })
                      }
                    >
                      <X size={14} />
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>

          {canManage && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
              <button type="button" className="btn btn-primary" disabled={savingPlan} onClick={() => void handleSavePlan()}>
                <Save size={15} />
                {savingPlan ? 'Saving...' : 'Save Semester Plan'}
              </button>
            </div>
          )}
        </div>
      )}

      {/* Override Modal */}
      {overrideStudent && (
        <div className="pp-modal-backdrop" onClick={() => setOverrideStudent(null)}>
          <div className="pp-modal" onClick={(e) => e.stopPropagation()}>
            <div className="pp-modal-header">
              <div>
                <h3 style={{ margin: 0, fontSize: '1rem' }}>
                  Student Payment Extension / Override
                </h3>
                <div style={{ fontSize: '0.78rem', color: 'var(--text-muted)' }}>
                  {overrideStudent.student_id} — {overrideStudent.name} ({overrideStudent.college})
                </div>
              </div>
              <button type="button" className="btn btn-secondary btn-sm" onClick={() => setOverrideStudent(null)}>
                <X size={14} />
              </button>
            </div>

            {!ovUseCustomSchedule && (
              <div className="pp-setup-grid">
                <div className="pp-field">
                  <label htmlFor="ov-seq">Target Installment</label>
                  <select id="ov-seq" className="form-control" value={ovSeq} onChange={(e) => setOvSeq(e.target.value)}>
                    <option value="">All Unpaid Installments</option>
                    {overrideStudent.installments.map((i) => (
                      <option key={i.seq} value={i.seq}>#{i.seq} {i.label} (Due {i.due_date})</option>
                    ))}
                  </select>
                </div>
                <div className="pp-field">
                  <label htmlFor="ov-date">Extended Due Date</label>
                  <input
                    id="ov-date"
                    type="date"
                    className="form-control"
                    value={ovDueDate}
                    onChange={(e) => setOvDueDate(e.target.value)}
                  />
                </div>
              </div>
            )}

            <label className="pp-switch-row">
              <input
                type="checkbox"
                checked={ovUseCustomSchedule}
                onChange={(e) => setOvUseCustomSchedule(e.target.checked)}
              />
              Use custom installment split & schedule for this student ({ovCustomPctTotal.toFixed(2)}% total)
            </label>

            {ovUseCustomSchedule && (
              <div className="pp-inst-editor" style={{ marginTop: 0 }}>
                <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() =>
                      setOvCustomSchedule((prev) => [
                        ...prev,
                        {
                          seq: prev.length + 1,
                          label: `Installment ${prev.length + 1}`,
                          percentage: Math.max(0, Number((100 - ovCustomPctTotal).toFixed(2))),
                          due_date: prev[prev.length - 1]?.due_date || new Date().toISOString().slice(0, 10),
                          grace_days: 7,
                        },
                      ])
                    }
                  >
                    <Plus size={13} />
                    Add Custom Installment
                  </button>
                </div>
                <div className="pp-inst-row pp-inst-header">
                  <span>#</span>
                  <span>Installment Label</span>
                  <span>Split %</span>
                  <span>Due Date</span>
                  <span>Grace Days</span>
                  <span />
                </div>
                {ovCustomSchedule.map((ci, idx) => (
                  <div className="pp-inst-row" key={idx}>
                    <span style={{ fontWeight: 700, fontSize: '0.8rem', color: 'var(--text-muted)' }}>#{idx + 1}</span>
                    <input
                      type="text"
                      className="form-control"
                      value={ci.label}
                      onChange={(e) => {
                        const next = [...ovCustomSchedule];
                        next[idx] = { ...next[idx], label: e.target.value };
                        setOvCustomSchedule(next);
                      }}
                    />
                    <input
                      type="number"
                      min={0.01}
                      max={100}
                      step="0.01"
                      className="form-control"
                      value={ci.percentage}
                      onChange={(e) => {
                        const next = [...ovCustomSchedule];
                        next[idx] = { ...next[idx], percentage: Number(e.target.value) };
                        setOvCustomSchedule(next);
                      }}
                    />
                    <input
                      type="date"
                      className="form-control"
                      value={ci.due_date}
                      onChange={(e) => {
                        const next = [...ovCustomSchedule];
                        next[idx] = { ...next[idx], due_date: e.target.value };
                        setOvCustomSchedule(next);
                      }}
                    />
                    <input
                      type="number"
                      min={0}
                      max={365}
                      className="form-control"
                      value={ci.grace_days}
                      onChange={(e) => {
                        const next = [...ovCustomSchedule];
                        next[idx] = { ...next[idx], grace_days: Number(e.target.value) };
                        setOvCustomSchedule(next);
                      }}
                    />
                    {ovCustomSchedule.length > 1 && (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() =>
                          setOvCustomSchedule((prev) =>
                            prev.filter((_, j) => j !== idx).map((x, j) => ({ ...x, seq: j + 1 }))
                          )
                        }
                      >
                        <X size={13} />
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}

            <div className="pp-setup-grid">
              <label className="pp-switch-row">
                <input type="checkbox" checked={ovExemptLate} onChange={(e) => setOvExemptLate(e.target.checked)} />
                Exempt from Late Fees
              </label>
              <label className="pp-switch-row">
                <input type="checkbox" checked={ovExemptHold} onChange={(e) => setOvExemptHold(e.target.checked)} />
                Exempt from Financial Hold & Hold Fee
              </label>
            </div>

            <div className="pp-field">
              <label htmlFor="ov-notes">Approval Notes</label>
              <input
                id="ov-notes"
                type="text"
                className="form-control"
                placeholder="Reason / dean or finance approval reference..."
                value={ovNotes}
                onChange={(e) => setOvNotes(e.target.value)}
              />
            </div>

            <div style={{ display: 'flex', justifyContent: 'space-between', gap: '0.5rem' }}>
              {overrideStudent.override ? (
                <button type="button" className="btn btn-danger btn-sm" disabled={ovBusy} onClick={() => void handleClearOverride()}>
                  Remove Override
                </button>
              ) : <span />}
              <div style={{ display: 'flex', gap: '0.5rem' }}>
                <button type="button" className="btn btn-secondary" onClick={() => setOverrideStudent(null)}>
                  Cancel
                </button>
                <button type="button" className="btn btn-primary" disabled={ovBusy} onClick={() => void handleSaveOverride()}>
                  Save Override
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
