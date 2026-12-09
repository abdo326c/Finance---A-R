import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import axios from 'axios';
import {
  Building2, Plus, Pencil, Download, Receipt, Wallet, SlidersHorizontal, Users, Search, Trash2, X, Layers,
} from 'lucide-react';
import { api } from '../utils/api';
import { useToast } from '../context/useToast';
import { useLookups } from '../context/useLookups';
import { getApiErrorMessage } from '../utils/apiError';
import { isAccountantOrAdmin, isAdmin } from '../utils/auth';
import PageHeader from '../components/PageHeader';
import StudentAutocomplete from '../components/StudentAutocomplete';
import './Sponsors.css';

interface Balance { total_debit: number; total_credit: number; balance: number }

interface SponsorRow {
  id: number;
  name: string;
  sponsor_type: string;
  contact_name: string | null;
  email: string | null;
  phone: string | null;
  tax_id: string | null;
  notes: string | null;
  is_active: boolean;
  student_count: number;
  balances: Record<string, Balance>;
}

interface Entry {
  reference_no: string;
  transaction_type: string;
  student_id: number | null;
  student_name: string | null;
  description: string | null;
  debit: number;
  credit: number;
  currency: string;
  entry_date: string | null;
  term: string | null;
  academic_year: number | null;
  source_ref: string | null;
  external_ref: string | null;
}

interface SponsorStudent {
  student_id: number;
  student_name: string | null;
  college: string | null;
  currently_linked: boolean;
  currency: string;
  charged: number;
  paid: number;
}

interface Detail { sponsor: SponsorRow; entries: Entry[]; students: SponsorStudent[] }

interface Share {
  source_ref: string;
  student_id: number;
  student_name: string | null;
  description: string | null;
  amount: number;
  currency: string;
  term: string;
  academic_year: number;
}

type Panel = null | 'bill' | 'charge' | 'payment' | 'adjustment' | 'edit' | 'new';

const SPONSOR_TYPES = ['Corporate', 'Organization', 'Government', 'Individual', 'Other'];
const today = () => new Date().toISOString().slice(0, 10);
const fmt = (n: number) => n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const EMPTY_SPONSOR = {
  name: '', sponsor_type: 'Corporate', contact_name: '', email: '', phone: '', tax_id: '', notes: '', is_active: true,
};

const LAST_SPONSOR_KEY = 'ar.sponsors.lastId';

function initialSponsorId(): number | null {
  const fromUrl = Number(new URLSearchParams(window.location.search).get('id'));
  if (Number.isInteger(fromUrl) && fromUrl > 0) return fromUrl;
  const saved = Number(localStorage.getItem(LAST_SPONSOR_KEY));
  return Number.isInteger(saved) && saved > 0 ? saved : null;
}

export default function Sponsors() {
  const { toast, confirm } = useToast();
  const { lookups } = useLookups();
  const canPost = isAccountantOrAdmin();
  const admin = isAdmin();

  const [sponsors, setSponsors] = useState<SponsorRow[]>([]);
  const [query, setQuery] = useState('');
  // Start from the sponsor in the URL (?id=) or the one viewed last, so its
  // detail loads alongside the list instead of after it.
  const [selectedId, setSelectedId] = useState<number | null>(initialSponsorId);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [tab, setTab] = useState<'ledger' | 'students'>('ledger');
  const [panel, setPanel] = useState<Panel>(null);
  const [busy, setBusy] = useState(false);

  const [form, setForm] = useState({ ...EMPTY_SPONSOR });
  const defaultTerm = lookups.terms[0] || 'Fall';
  const defaultYear = Number(lookups.years[0] || new Date().getFullYear());
  const [post, setPost] = useState({
    student_id: '', amount: '', currency: 'EGP', term: defaultTerm, academic_year: defaultYear,
    entry_date: today(), description: '', external_ref: '',
  });
  const [billTerm, setBillTerm] = useState(defaultTerm);
  const [billYear, setBillYear] = useState<number | ''>(defaultYear);
  const [shares, setShares] = useState<Share[]>([]);
  const [shareSel, setShareSel] = useState<Set<string>>(new Set());

  const loadList = useCallback(async () => {
    try {
      const res = await api.get<SponsorRow[]>('/api/sponsors');
      setSponsors(res.data);
      setSelectedId(prev => (prev != null && res.data.some(s => s.id === prev) ? prev : res.data[0]?.id ?? null));
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to load sponsors.'));
    }
  }, [toast]);

  // Only the newest detail request may fill the page (fast clicks between sponsors).
  const detailAbortRef = useRef<AbortController | null>(null);
  useEffect(() => () => detailAbortRef.current?.abort(), []);
  const loadDetail = useCallback(async (id: number) => {
    detailAbortRef.current?.abort();
    const controller = new AbortController();
    detailAbortRef.current = controller;
    try {
      const res = await api.get<Detail>(`/api/sponsors/${id}`, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setDetail(res.data);
      localStorage.setItem(LAST_SPONSOR_KEY, String(id));
    } catch (err) {
      if (axios.isCancel(err) || controller.signal.aborted) return;
      // A remembered sponsor that no longer exists: the list picks another one.
      if (axios.isAxiosError(err) && err.response?.status === 404) {
        localStorage.removeItem(LAST_SPONSOR_KEY);
        return;
      }
      toast.error(getApiErrorMessage(err, 'Failed to load sponsor.'));
    }
  }, [toast]);

  useEffect(() => {
    const timer = window.setTimeout(() => { void loadList(); }, 0);
    return () => window.clearTimeout(timer);
  }, [loadList]);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (selectedId != null) void loadDetail(selectedId);
      else setDetail(null);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [selectedId, loadDetail]);

  const refresh = async () => {
    await Promise.all([loadList(), selectedId != null ? loadDetail(selectedId) : Promise.resolve()]);
  };

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? sponsors.filter(s => s.name.toLowerCase().includes(q) || s.sponsor_type.toLowerCase().includes(q)) : sponsors;
  }, [query, sponsors]);

  const openPanel = (p: Panel) => {
    if (p === 'edit' && detail) {
      const s = detail.sponsor;
      setForm({
        name: s.name, sponsor_type: s.sponsor_type, contact_name: s.contact_name || '', email: s.email || '',
        phone: s.phone || '', tax_id: s.tax_id || '', notes: s.notes || '', is_active: s.is_active,
      });
    } else if (p === 'new') {
      setForm({ ...EMPTY_SPONSOR });
    } else {
      setPost(prev => ({ ...prev, student_id: '', amount: '', description: '', external_ref: '', entry_date: today() }));
    }
    if (p === 'bill') {
      setShares([]);
      setShareSel(new Set());
    }
    setPanel(prev => (prev === p ? null : p));
  };

  const saveSponsor = async () => {
    if (!form.name.trim()) {
      toast.warning('Sponsor name is required.');
      return;
    }
    setBusy(true);
    try {
      const body = { ...form, name: form.name.trim() };
      if (panel === 'new') {
        const res = await api.post<SponsorRow>('/api/sponsors', body);
        toast.success(`Sponsor "${res.data.name}" created.`);
        setSelectedId(res.data.id);
      } else if (detail) {
        await api.put(`/api/sponsors/${detail.sponsor.id}`, body);
        toast.success('Sponsor updated.');
      }
      setPanel(null);
      await refresh();
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to save sponsor.'));
    } finally {
      setBusy(false);
    }
  };

  const loadShares = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const params: Record<string, string | number> = {};
      if (billTerm) params.term = billTerm;
      if (billYear) params.academic_year = billYear;
      const res = await api.get<{ rows: Share[] }>(`/api/sponsors/${detail.sponsor.id}/unbilled-shares`, { params });
      setShares(res.data.rows);
      setShareSel(new Set(res.data.rows.map(r => r.source_ref)));
      if (res.data.rows.length === 0) toast.info('No unbilled sponsor shares for this term.');
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to load sponsor shares.'));
    } finally {
      setBusy(false);
    }
  };

  const billShares = async () => {
    if (!detail || shareSel.size === 0) return;
    setBusy(true);
    try {
      const res = await api.post<{ posted_count: number; totals: Record<string, number> }>(
        `/api/sponsors/${detail.sponsor.id}/bill-shares`,
        { term: billTerm || null, academic_year: billYear || null, source_refs: Array.from(shareSel) },
      );
      const totals = Object.entries(res.data.totals).map(([c, v]) => `${fmt(v)} ${c}`).join(' + ');
      toast.success(`Billed ${res.data.posted_count} student share(s) to ${detail.sponsor.name}: ${totals}.`);
      setPanel(null);
      await refresh();
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to bill sponsor shares.'));
    } finally {
      setBusy(false);
    }
  };

  const submitPosting = async () => {
    if (!detail || !panel) return;
    const amount = Number(String(post.amount).replace(/,/g, ''));
    if (!Number.isFinite(amount) || amount === 0 || (panel !== 'adjustment' && amount < 0)) {
      toast.warning(panel === 'adjustment' ? 'Enter a non-zero amount (negative reduces the balance).' : 'Enter a positive amount.');
      return;
    }
    const sid = post.student_id.trim() ? Number(post.student_id.trim()) : null;
    if (panel === 'charge' && !sid) {
      toast.warning('Choose the student whose tuition is being billed to the sponsor.');
      return;
    }
    if (panel === 'adjustment' && !post.description.trim()) {
      toast.warning('A description is required for adjustments.');
      return;
    }
    const base = {
      amount, currency: post.currency, entry_date: post.entry_date,
      description: post.description.trim() || null,
    };
    const path = { charge: 'charges', payment: 'payments', adjustment: 'adjustments' }[panel as 'charge' | 'payment' | 'adjustment'];
    const body = panel === 'charge'
      ? { ...base, student_id: sid, term: post.term, academic_year: post.academic_year }
      : panel === 'payment'
        ? { ...base, external_ref: post.external_ref.trim() || null, student_id: sid,
            term: sid ? post.term : null, academic_year: sid ? post.academic_year : null }
        : { ...base, student_id: sid, term: sid ? post.term : null, academic_year: sid ? post.academic_year : null };
    setBusy(true);
    try {
      const res = await api.post<{ reference_no: string }>(`/api/sponsors/${detail.sponsor.id}/${path}`, body);
      toast.success(`Posted ${res.data.reference_no}.`);
      setPanel(null);
      await refresh();
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to post.'));
    } finally {
      setBusy(false);
    }
  };

  const deleteEntry = async (ref: string) => {
    const ok = await confirm({
      title: 'Delete sponsor entry?',
      message: `Delete ${ref} from this sponsor's ledger? This cannot be undone.`,
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/sponsors/transactions/${encodeURIComponent(ref)}`);
      toast.success(`${ref} deleted.`);
      await refresh();
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to delete entry.'));
    }
  };

  const exportStatement = async () => {
    if (!detail) return;
    try {
      const res = await api.get(`/api/sponsors/${detail.sponsor.id}/statement.xlsx`, { responseType: 'blob' });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const a = document.createElement('a');
      a.href = url;
      a.download = `Sponsor_Statement_${detail.sponsor.name.replace(/[^\w -]/g, '_')}.xlsx`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(getApiErrorMessage(err, 'Failed to export statement.'));
    }
  };

  const balanceList = (b: Record<string, Balance>) => {
    const items = Object.entries(b).filter(([, v]) => Math.abs(v.balance) >= 0.005);
    if (items.length === 0) return <span className="text-muted">Settled</span>;
    return items.map(([cur, v]) => (
      <span key={cur} className={`numeric ${v.balance > 0 ? 'spn-due' : 'spn-credit'}`}>{fmt(v.balance)} {cur}</span>
    ));
  };

  const sp = detail?.sponsor;
  const currencies = sp ? Object.keys(sp.balances) : [];
  const shareTotal = shares.filter(s => shareSel.has(s.source_ref))
    .reduce<Record<string, number>>((acc, s) => ({ ...acc, [s.currency]: (acc[s.currency] || 0) + s.amount }), {});

  const termYearFields = (
    <>
      <div className="form-group">
        <label>Term</label>
        <select value={post.term} onChange={e => setPost({ ...post, term: e.target.value })}>
          {lookups.terms.map(t => <option key={t} value={t}>{t}</option>)}
        </select>
      </div>
      <div className="form-group">
        <label>Year</label>
        <select value={post.academic_year} onChange={e => setPost({ ...post, academic_year: Number(e.target.value) })}>
          {lookups.years.map(y => <option key={y} value={y}>{y}</option>)}
        </select>
      </div>
    </>
  );

  return (
    <div className="page-container">
      <PageHeader
        title="Sponsor Accounts"
        subtitle="Corporate and organization accounts that pay students' tuition, with their own ledger and balance."
        actions={canPost ? (
          <button type="button" className="btn-primary" onClick={() => openPanel('new')}>
            <Plus size={16} /> New Sponsor
          </button>
        ) : undefined}
      />

      {(panel === 'new' || panel === 'edit') && (
        <div className="card stack-md spn-panel">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">{panel === 'new' ? 'New Sponsor' : `Edit ${sp?.name}`}</h3>
            <button type="button" className="btn-icon" aria-label="Close" onClick={() => setPanel(null)}><X size={16} /></button>
          </div>
          <div className="form-grid cols-3">
            <div className="form-group">
              <label>Name</label>
              <input type="text" value={form.name} onChange={e => setForm({ ...form, name: e.target.value })} placeholder="e.g. Valeo Egypt" />
            </div>
            <div className="form-group">
              <label>Type</label>
              <select value={form.sponsor_type} onChange={e => setForm({ ...form, sponsor_type: e.target.value })}>
                {SPONSOR_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
              </select>
            </div>
            <div className="form-group">
              <label>Contact Person</label>
              <input type="text" value={form.contact_name} onChange={e => setForm({ ...form, contact_name: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Email</label>
              <input type="email" value={form.email} onChange={e => setForm({ ...form, email: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Phone</label>
              <input type="text" value={form.phone} onChange={e => setForm({ ...form, phone: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Tax Registration No.</label>
              <input type="text" value={form.tax_id} onChange={e => setForm({ ...form, tax_id: e.target.value })} />
            </div>
          </div>
          <div className="form-group">
            <label>Notes</label>
            <input type="text" value={form.notes} onChange={e => setForm({ ...form, notes: e.target.value })} placeholder="Agreement terms, billing address…" />
          </div>
          <div className="row-between">
            <label className="checkbox-label">
              <input type="checkbox" checked={form.is_active} onChange={e => setForm({ ...form, is_active: e.target.checked })} />
              Active (inactive sponsors cannot receive new postings)
            </label>
            <button type="button" className="btn-primary" disabled={busy} onClick={saveSponsor}>
              {busy ? <span className="spinner-small" /> : null} Save Sponsor
            </button>
          </div>
        </div>
      )}

      <div className="spn-layout">
        <aside className="card card-flush spn-list">
          <div className="spn-search">
            <Search size={14} />
            <input type="text" value={query} onChange={e => setQuery(e.target.value)} placeholder="Search sponsors…" />
          </div>
          {filtered.length === 0 ? (
            <div className="empty-state" style={{ border: 'none' }}>
              <div className="empty-state-icon"><Building2 size={20} /></div>
              <p>{sponsors.length === 0 ? 'No sponsors yet.' : 'No sponsors match your search.'}</p>
            </div>
          ) : (
            <ul>
              {filtered.map(s => (
                <li key={s.id}>
                  <button
                    type="button"
                    className={`spn-list-item ${s.id === selectedId ? 'active' : ''}`}
                    onClick={() => { setSelectedId(s.id); setPanel(null); }}
                  >
                    <span className="spn-list-name">
                      {s.name}
                      {!s.is_active && <span className="badge badge-neutral">Inactive</span>}
                    </span>
                    <span className="spn-list-meta">
                      <span>{s.sponsor_type} · {s.student_count} student{s.student_count === 1 ? '' : 's'}</span>
                      <span className="spn-list-bal">{balanceList(s.balances)}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </aside>

        <section className="spn-detail">
          {!sp ? (
            <div className="card empty-state">
              <div className="empty-state-icon"><Building2 size={20} /></div>
              <h3>No sponsor selected</h3>
              <p>Create a sponsor or pick one from the list.</p>
            </div>
          ) : (
            <>
              <div className="card stack-md">
                <div className="row-between" style={{ flexWrap: 'wrap', gap: '10px' }}>
                  <div>
                    <h2 className="spn-title">{sp.name}</h2>
                    <div className="text-muted spn-subtitle">
                      {sp.sponsor_type}
                      {sp.contact_name ? ` · ${sp.contact_name}` : ''}
                      {sp.email ? ` · ${sp.email}` : ''}
                      {sp.phone ? ` · ${sp.phone}` : ''}
                    </div>
                  </div>
                  <div className="row-gap">
                    <button type="button" className="btn-secondary btn-sm" onClick={exportStatement}>
                      <Download size={14} /> Statement
                    </button>
                    {canPost && (
                      <button type="button" className="btn-secondary btn-sm" onClick={() => openPanel('edit')}>
                        <Pencil size={14} /> Edit
                      </button>
                    )}
                  </div>
                </div>

                {(currencies.length ? currencies : ['EGP']).map(cur => {
                  const b = sp.balances[cur] || { total_debit: 0, total_credit: 0, balance: 0 };
                  const tag = currencies.length > 1 ? ` · ${cur}` : '';
                  return (
                    <div className="spn-stats" key={cur}>
                      <div className="spn-stat">
                        <span className="spn-stat-label">Charged{tag}</span>
                        <span className="spn-stat-value">{fmt(b.total_debit)} {cur}</span>
                      </div>
                      <div className="spn-stat">
                        <span className="spn-stat-label">Paid / Credited{tag}</span>
                        <span className="spn-stat-value">{fmt(b.total_credit)} {cur}</span>
                      </div>
                      <div className="spn-stat">
                        <span className="spn-stat-label">{b.balance > 0.004 ? 'Balance Due' : b.balance < -0.004 ? 'Credit Balance' : 'Balance'}{tag}</span>
                        <span className={`spn-stat-value ${b.balance > 0.004 ? 'spn-due' : ''}`}>{fmt(Math.abs(b.balance))} {cur}</span>
                      </div>
                    </div>
                  );
                })}

                {canPost && sp.is_active && (
                  <div className="spn-actions">
                    <button type="button" className={`btn-secondary btn-sm ${panel === 'bill' ? 'is-on' : ''}`} onClick={() => openPanel('bill')}>
                      <Layers size={14} /> Bill Sponsor Shares
                    </button>
                    <button type="button" className={`btn-secondary btn-sm ${panel === 'charge' ? 'is-on' : ''}`} onClick={() => openPanel('charge')}>
                      <Receipt size={14} /> Charge Student Tuition
                    </button>
                    <button type="button" className={`btn-secondary btn-sm ${panel === 'payment' ? 'is-on' : ''}`} onClick={() => openPanel('payment')}>
                      <Wallet size={14} /> Record Payment
                    </button>
                    <button type="button" className={`btn-secondary btn-sm ${panel === 'adjustment' ? 'is-on' : ''}`} onClick={() => openPanel('adjustment')}>
                      <SlidersHorizontal size={14} /> Adjustment
                    </button>
                  </div>
                )}

                {panel === 'bill' && (
                  <div className="spn-subpanel stack-md">
                    <p className="text-muted spn-help">
                      Bills the <strong>Sponsor Share</strong> scholarship credits of students linked to {sp.name} to this
                      account. Each student credit can be billed only once.
                    </p>
                    <div className="filter-bar">
                      <div className="form-group">
                        <label>Term</label>
                        <select value={billTerm} onChange={e => setBillTerm(e.target.value)}>
                          <option value="">All terms</option>
                          {lookups.terms.map(t => <option key={t} value={t}>{t}</option>)}
                        </select>
                      </div>
                      <div className="form-group">
                        <label>Year</label>
                        <select value={billYear} onChange={e => setBillYear(e.target.value ? Number(e.target.value) : '')}>
                          <option value="">All years</option>
                          {lookups.years.map(y => <option key={y} value={y}>{y}</option>)}
                        </select>
                      </div>
                      <button type="button" className="btn-secondary" disabled={busy} onClick={loadShares}>
                        <Search size={14} /> Find Unbilled Shares
                      </button>
                    </div>
                    {shares.length > 0 && (
                      <>
                        <div className="table-responsive">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th style={{ width: 36 }}>
                                  <input
                                    type="checkbox"
                                    aria-label="Select all shares"
                                    checked={shareSel.size === shares.length}
                                    onChange={e => setShareSel(e.target.checked ? new Set(shares.map(s => s.source_ref)) : new Set())}
                                  />
                                </th>
                                <th>Student</th>
                                <th>Term</th>
                                <th>Student Ref</th>
                                <th>Description</th>
                                <th style={{ textAlign: 'right' }}>Amount</th>
                              </tr>
                            </thead>
                            <tbody>
                              {shares.map(s => (
                                <tr key={s.source_ref}>
                                  <td>
                                    <input
                                      type="checkbox"
                                      aria-label={`Select ${s.source_ref}`}
                                      checked={shareSel.has(s.source_ref)}
                                      onChange={() => setShareSel(prev => {
                                        const next = new Set(prev);
                                        if (next.has(s.source_ref)) next.delete(s.source_ref); else next.add(s.source_ref);
                                        return next;
                                      })}
                                    />
                                  </td>
                                  <td><span className="numeric">{s.student_id}</span> · {s.student_name || '—'}</td>
                                  <td>{s.term} {s.academic_year}</td>
                                  <td className="numeric">{s.source_ref}</td>
                                  <td>{s.description || '—'}</td>
                                  <td className="numeric" style={{ textAlign: 'right' }}>{fmt(s.amount)} {s.currency}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                        <div className="row-between">
                          <span className="text-muted">
                            {shareSel.size} selected · {Object.entries(shareTotal).map(([c, v]) => `${fmt(v)} ${c}`).join(' + ') || '0.00'}
                          </span>
                          <button type="button" className="btn-primary" disabled={busy || shareSel.size === 0} onClick={billShares}>
                            Bill {shareSel.size} Share(s) to {sp.name}
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                )}

                {(panel === 'charge' || panel === 'payment' || panel === 'adjustment') && (
                  <div className="spn-subpanel stack-md">
                    <p className="text-muted spn-help">
                      {panel === 'charge' && `Bills a student's tuition (or any amount for that student) to ${sp.name}. The student's own balance is not changed — give the student a Sponsor Share scholarship for that.`}
                      {panel === 'payment' && `Money received from ${sp.name}. Optionally tie it to one student.`}
                      {panel === 'adjustment' && 'Positive amounts increase what the sponsor owes; negative amounts reduce it (e.g. a write-off or agreed discount).'}
                    </p>
                    <div className="form-grid cols-3">
                      <div className="form-group">
                        <label>Student{panel === 'charge' ? '' : ' (optional)'}</label>
                        <StudentAutocomplete value={post.student_id} onChange={v => setPost({ ...post, student_id: v })} placeholder="Search ID or name..." />
                      </div>
                      <div className="form-group">
                        <label>Amount</label>
                        <input type="text" inputMode="decimal" value={post.amount} onChange={e => setPost({ ...post, amount: e.target.value })}
                               placeholder={panel === 'adjustment' ? 'e.g. -500' : '0.00'} />
                      </div>
                      <div className="form-group">
                        <label>Currency</label>
                        <select value={post.currency} onChange={e => setPost({ ...post, currency: e.target.value })}>
                          <option value="EGP">EGP</option>
                          <option value="USD">USD</option>
                        </select>
                      </div>
                      <div className="form-group">
                        <label>Date</label>
                        <input type="date" value={post.entry_date} onChange={e => setPost({ ...post, entry_date: e.target.value })} />
                      </div>
                      {(panel === 'charge' || post.student_id.trim()) && termYearFields}
                      {panel === 'payment' && (
                        <div className="form-group">
                          <label>Cheque / Transfer Ref</label>
                          <input type="text" value={post.external_ref} onChange={e => setPost({ ...post, external_ref: e.target.value })} />
                        </div>
                      )}
                    </div>
                    <div className="form-group">
                      <label>Description{panel === 'adjustment' ? '' : ' (optional)'}</label>
                      <input type="text" value={post.description} onChange={e => setPost({ ...post, description: e.target.value })} />
                    </div>
                    <div className="row-between">
                      <span />
                      <button type="button" className="btn-primary" disabled={busy} onClick={submitPosting}>
                        {busy ? <span className="spinner-small" /> : null}
                        {panel === 'charge' ? 'Post Charge' : panel === 'payment' ? 'Record Payment' : 'Post Adjustment'}
                      </button>
                    </div>
                  </div>
                )}
              </div>

              <div className="card card-flush">
                <div className="tabs spn-tabs">
                  <button type="button" className={`tab-btn ${tab === 'ledger' ? 'active' : ''}`} onClick={() => setTab('ledger')}>
                    <Receipt size={14} /> Ledger ({detail?.entries.length ?? 0})
                  </button>
                  <button type="button" className={`tab-btn ${tab === 'students' ? 'active' : ''}`} onClick={() => setTab('students')}>
                    <Users size={14} /> Students ({new Set(detail?.students.map(s => s.student_id)).size})
                  </button>
                </div>

                {tab === 'ledger' ? (
                  detail && detail.entries.length > 0 ? (
                    <div className="table-responsive">
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>Date</th>
                            <th>Ref No</th>
                            <th>Type</th>
                            <th>Student</th>
                            <th>Term</th>
                            <th>Description</th>
                            <th style={{ textAlign: 'right' }}>Debit</th>
                            <th style={{ textAlign: 'right' }}>Credit</th>
                            {admin && <th />}
                          </tr>
                        </thead>
                        <tbody>
                          {detail.entries.map(e => (
                            <tr key={e.reference_no}>
                              <td className="numeric">{e.entry_date || '—'}</td>
                              <td className="numeric">{e.reference_no}</td>
                              <td>{e.transaction_type.replace('Sponsor ', '')}</td>
                              <td>{e.student_id ? <><span className="numeric">{e.student_id}</span>{e.student_name ? ` · ${e.student_name}` : ''}</> : '—'}</td>
                              <td>{e.term ? `${e.term} ${e.academic_year ?? ''}` : '—'}</td>
                              <td>
                                {e.description || '—'}
                                {e.external_ref ? <span className="text-muted"> · {e.external_ref}</span> : null}
                              </td>
                              <td className="numeric" style={{ textAlign: 'right' }}>{e.debit ? `${fmt(e.debit)} ${e.currency}` : '—'}</td>
                              <td className="numeric" style={{ textAlign: 'right' }}>{e.credit ? `${fmt(e.credit)} ${e.currency}` : '—'}</td>
                              {admin && (
                                <td>
                                  <button type="button" className="btn-icon btn-icon-danger" aria-label={`Delete ${e.reference_no}`}
                                          onClick={() => deleteEntry(e.reference_no)}>
                                    <Trash2 size={14} />
                                  </button>
                                </td>
                              )}
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <div className="empty-state" style={{ border: 'none' }}><p>No entries yet.</p></div>
                  )
                ) : detail && detail.students.length > 0 ? (
                  <div className="table-responsive">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Student ID</th>
                          <th>Name</th>
                          <th>College</th>
                          <th>Linked</th>
                          <th style={{ textAlign: 'right' }}>Charged to Sponsor</th>
                          <th style={{ textAlign: 'right' }}>Paid for Student</th>
                        </tr>
                      </thead>
                      <tbody>
                        {detail.students.map(s => (
                          <tr key={`${s.student_id}-${s.currency}`}>
                            <td className="numeric">{s.student_id}</td>
                            <td>{s.student_name || '—'}</td>
                            <td>{s.college || '—'}</td>
                            <td>{s.currently_linked ? <span className="badge badge-success">Current</span> : <span className="badge badge-neutral">Past</span>}</td>
                            <td className="numeric" style={{ textAlign: 'right' }}>{fmt(s.charged)} {s.currency}</td>
                            <td className="numeric" style={{ textAlign: 'right' }}>{fmt(s.paid)} {s.currency}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <div className="empty-state" style={{ border: 'none' }}>
                    <p>No students linked. Set a student's sponsor in Student Explorer (or Bulk Sponsors) using this exact name.</p>
                  </div>
                )}
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  );
}
