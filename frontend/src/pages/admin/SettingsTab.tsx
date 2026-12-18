import React, { useState, useEffect, useCallback } from 'react';
import { Upload, Plus, Trash2, Calendar } from 'lucide-react';
import DataTable from 'react-data-table-component';
import { api } from '../../utils/api';
import { useLookups } from '../../context/useLookups';
import { useToast } from '../../context/useToast';
import { getApiErrorMessage } from '../../utils/apiError';
import { currentAcademicYear } from '../../utils/academicYear';

type LookupKey = 'VALID_COLLEGES' | 'VALID_TERMS' | 'VALID_STATUSES';
type LookupSettings = Record<LookupKey, string[]>;

interface ScholarshipTypeItem {
  id: number;
  name: string;
}

interface ScholarshipMappingItem {
  id: number;
  charge_code: string;
  scholarship_type_name: string;
}

/** Admin → System Settings: active period, lookup lists, scholarship types and charge-code mappings. */
export default function SettingsTab() {
  const { lookups, refreshLookups } = useLookups();
  const { toast, confirm } = useToast();
  const [settings, setSettings] = useState<LookupSettings | null>(null);
  const [scholarshipMappings, setScholarshipMappings] = useState<ScholarshipMappingItem[]>([]);
  const [scholarshipTypes, setScholarshipTypes] = useState<ScholarshipTypeItem[]>([]);

  // New lookup inputs
  const [newCollege, setNewCollege] = useState('');
  const [newTerm, setNewTerm] = useState('');
  const [newStatus, setNewStatus] = useState('');
  const [newScholarship, setNewScholarship] = useState('');
  const [newMappingCode, setNewMappingCode] = useState('');
  const [newMappingType, setNewMappingType] = useState('');

  // Active academic period form overrides
  const [activeAyInput, setActiveAyInput] = useState<string | null>(null);
  const [activeTermInput, setActiveTermInput] = useState<string | null>(null);
  const [savingPeriod, setSavingPeriod] = useState(false);

  const currentAyValue = activeAyInput ?? lookups.active_academic_year;
  const currentTermValue = activeTermInput ?? lookups.active_term;

  const handleSaveActivePeriod = async () => {
    setSavingPeriod(true);
    try {
      const res = await api.put<{ message?: string }>('/api/lookups/active-period', {
        academic_year: currentAyValue.trim(),
        term: currentTermValue,
      });
      await refreshLookups();
      setActiveAyInput(null);
      setActiveTermInput(null);
      toast.success(res.data?.message || 'Active period updated.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to update active period.'));
    } finally {
      setSavingPeriod(false);
    }
  };

  const fetchMappings = useCallback(async () => {
    try {
      const res = await api.get<ScholarshipMappingItem[]>('/api/lookups/scholarship_mappings');
      setScholarshipMappings(res.data);
    } catch (e) {
      console.error("Failed to fetch mappings", e);
    }
  }, []);

  const fetchSettings = useCallback(async () => {
    try {
      const [lookupsRes, schRes] = await Promise.all([
        api.get<LookupSettings>('/api/lookups/manage'),
        api.get<ScholarshipTypeItem[]>('/api/lookups/scholarship_types')
      ]);
      setSettings(lookupsRes.data);
      setScholarshipTypes(schRes.data);
    } catch (e) {
      console.error(e);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const load = async () => {
      if (!active) return;
      await Promise.all([fetchSettings(), fetchMappings()]);
    };
    void load();
    return () => { active = false; };
  }, [fetchSettings, fetchMappings]);

  const saveList = async (key: LookupKey, values: string[]) => {
    try {
      await api.put(`/api/lookups/manage/${key}`, { values });
      setSettings((prev) => (prev ? { ...prev, [key]: values } : prev));
      void refreshLookups();
      toast.success('System setting updated.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, `Failed to save ${key}.`));
    }
  };

  const handleAddLookup = (key: LookupKey, newValue: string, setter: React.Dispatch<React.SetStateAction<string>>) => {
    if (!newValue.trim() || !settings) return;
    if (settings[key].includes(newValue.trim())) {
      toast.warning("Item already exists!");
      return;
    }
    const newList = [...settings[key], newValue.trim()];
    void saveList(key, newList);
    setter('');
  };

  const handleDeleteLookup = async (key: LookupKey, itemToRemove: string) => {
    if (!settings) return;
    const ok = await confirm({
      title: 'Remove Lookup Item?',
      message: `Are you sure you want to remove '${itemToRemove}'?`,
      confirmLabel: 'Remove',
      variant: 'danger',
    });
    if (!ok) return;
    const newList = settings[key].filter((i: string) => i !== itemToRemove);
    void saveList(key, newList);
  };

  const handleAddScholarship = async () => {
    if (!newScholarship.trim()) return;
    try {
      const res = await api.post('/api/lookups/scholarship_types', { name: newScholarship.trim() });
      setScholarshipTypes(prev => [...prev, { id: res.data.id, name: res.data.name }]);
      setNewScholarship('');
      void refreshLookups();
      toast.success('Scholarship type added.');
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, "Failed to add scholarship"));
    }
  };

  const handleDeleteScholarship = async (id: number, name: string) => {
    const ok = await confirm({
      title: 'Delete Scholarship Type?',
      message: `Are you sure you want to delete '${name}'?`,
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/lookups/scholarship_types/${id}`);
      setScholarshipTypes(prev => prev.filter(s => s.id !== id));
      void refreshLookups();
      toast.success('Scholarship type deleted.');
    } catch {
      toast.error("Failed to delete scholarship type");
    }
  };

  const customStyles = {
    table: { style: { backgroundColor: 'transparent' } },
    header: { style: { backgroundColor: 'transparent', color: 'var(--text-primary)' } },
    headRow: { style: { backgroundColor: 'var(--surface-hover)', color: 'var(--text-secondary)', borderBottom: '1px solid var(--border-color)' } },
    headCells: { style: { fontSize: '0.85rem', fontWeight: 600, textTransform: 'uppercase' as const } },
    rows: {
      style: {
        backgroundColor: 'transparent',
        color: 'var(--text-primary)',
        borderBottom: '1px solid var(--border-color)',
        '&:hover': { backgroundColor: 'var(--surface-hover)' },
      },
    },
    pagination: {
      style: { backgroundColor: 'transparent', color: 'var(--text-secondary)', borderTop: '1px solid var(--border-color)' },
      pageButtonsStyle: { color: 'var(--text-primary)', fill: 'var(--text-primary)' }
    }
  };

  const createColumns = (key: LookupKey) => [
    { name: 'Value', selector: (row: { value: string }) => row.value, sortable: true, grow: 2 },
    {
      name: 'Actions',
      cell: (row: { value: string }) => (
        <button type="button" className="btn-icon btn-icon-danger" onClick={() => handleDeleteLookup(key, row.value)} title="Remove">
          <Trash2 size={15} />
        </button>
      ),
      button: true,
      width: '90px',
    }
  ];

  const schColumns = [
    { name: 'ID', selector: (row: ScholarshipTypeItem) => row.id, sortable: true, width: '70px' },
    { name: 'Scholarship Name', selector: (row: ScholarshipTypeItem) => row.name, sortable: true, grow: 2 },
    {
      name: 'Actions',
      cell: (row: ScholarshipTypeItem) => (
        <button type="button" className="btn-icon btn-icon-danger" onClick={() => handleDeleteScholarship(row.id, row.name)} title="Remove">
          <Trash2 size={15} />
        </button>
      ),
      button: true,
      width: '90px',
    }
  ];

  const handleUploadMappings = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    
    const formData = new FormData();
    formData.append('file', file);
    
    try {
      const res = await api.post('/api/lookups/scholarship_mappings/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      toast.success(res.data.message);
      void fetchMappings();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to upload file"));
    } finally {
      e.target.value = '';
    }
  };

  const handleAddMapping = async () => {
    if (!newMappingCode.trim() || !newMappingType) return;
    try {
      await api.post('/api/lookups/scholarship_mappings', {
        charge_code: newMappingCode.trim(),
        scholarship_type_id: parseInt(newMappingType)
      });
      setNewMappingCode('');
      setNewMappingType('');
      toast.success('Mapping added');
      void fetchMappings();
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to add mapping"));
    }
  };

  const handleDeleteMapping = async (id: number) => {
    const ok = await confirm({
      title: 'Delete Mapping?',
      message: 'Are you sure you want to delete this scholarship charge-code mapping?',
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      await api.delete(`/api/lookups/scholarship_mappings/${id}`);
      toast.success('Mapping deleted');
      void fetchMappings();
    } catch {
      toast.error("Failed to delete mapping");
    }
  };

  if (!settings) return null;

  return (
    <div className="stack-lg animate-fade-in">
      <section className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Calendar size={17} className="text-primary" /> Active Academic Year &amp; Term</h3>
          <span className="badge badge-success">
            Current: {lookups.active_academic_year} &middot; {lookups.active_term} ({lookups.active_tx_year})
          </span>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.86rem' }}>
          Controls the default billing period and which yearly College + Level tuition price policy is applied during billing uploads.
        </p>
        <div className="filter-bar">
          <div className="form-group" style={{ maxWidth: '200px' }}>
            <label>Academic Year</label>
            <input
              type="text"
              placeholder={`e.g. ${currentAcademicYear()}`}
              value={currentAyValue}
              onChange={e => setActiveAyInput(e.target.value)}
            />
          </div>
          <div className="form-group" style={{ maxWidth: '180px' }}>
            <label>Active Term</label>
            <select value={currentTermValue} onChange={e => setActiveTermInput(e.target.value)}>
              {(settings.VALID_TERMS || lookups.terms).map((t: string) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>
          </div>
          <button type="button" className="btn-primary" onClick={handleSaveActivePeriod} disabled={savingPeriod}>
            {savingPeriod ? <span className="spinner-small" /> : 'Save Active Period'}
          </button>
        </div>
      </section>

      <div className="form-grid cols-2">
        <section className="card stack-md">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">Scholarship Types</h3>
          </div>
          <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
            <input
              type="text"
              placeholder="New Scholarship Type (e.g. SCH: Excellence %)"
              value={newScholarship}
              onChange={e => setNewScholarship(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAddScholarship()}
            />
            <button type="button" className="btn-primary" onClick={handleAddScholarship}>
              <Plus size={15} /> Add
            </button>
          </div>
          <div className="adm-dt-wrap">
            <DataTable
              columns={schColumns}
              data={scholarshipTypes}
              customStyles={customStyles}
              pagination
              paginationPerPage={5}
              paginationRowsPerPageOptions={[5, 10, 20]}
              noHeader
            />
          </div>
        </section>

        <section className="card stack-md">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">Scholarship Mappings</h3>
            <label htmlFor="mapping-upload" className="btn-secondary btn-sm">
              <Upload size={14} /> Bulk Upload (.xlsx)
            </label>
            <input
              type="file"
              id="mapping-upload"
              accept=".xlsx, .xls"
              style={{ display: 'none' }}
              onChange={handleUploadMappings}
            />
          </div>

          <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
            <input
              type="text"
              placeholder="Charge Code (e.g. MeritHiScl)"
              value={newMappingCode}
              onChange={e => setNewMappingCode(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAddMapping()}
            />
            <select value={newMappingType} onChange={e => setNewMappingType(e.target.value)}>
              <option value="">-- Category --</option>
              {scholarshipTypes.map((st) => (
                <option key={st.id} value={st.id}>{st.name}</option>
              ))}
            </select>
            <button type="button" className="btn-primary" onClick={handleAddMapping}>
              <Plus size={15} /> Add
            </button>
          </div>

          <div className="adm-dt-wrap">
            <DataTable
              columns={[
                { name: 'Charge Code', selector: (row: ScholarshipMappingItem) => row.charge_code, sortable: true },
                { name: 'Scholarship Category', selector: (row: ScholarshipMappingItem) => row.scholarship_type_name, sortable: true },
                {
                  name: 'Actions',
                  cell: (row: ScholarshipMappingItem) => (
                    <button
                      type="button"
                      onClick={() => handleDeleteMapping(row.id)}
                      className="btn-icon btn-icon-danger"
                      title="Delete Mapping"
                    >
                      <Trash2 size={15} />
                    </button>
                  ),
                  width: '90px',
                  center: true
                }
              ]}
              data={scholarshipMappings}
              customStyles={customStyles}
              pagination
              paginationPerPage={5}
              paginationRowsPerPageOptions={[5, 10, 20]}
              noHeader
            />
          </div>
        </section>
      </div>

      <div className="form-grid cols-3">
        <section className="card stack-md">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">Registered Colleges</h3>
          </div>
          <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
            <input
              type="text"
              placeholder="New College (e.g. ENG)"
              value={newCollege}
              onChange={e => setNewCollege(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}
            />
            <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_COLLEGES', newCollege, setNewCollege)}>
              <Plus size={15} /> Add
            </button>
          </div>
          <div className="adm-dt-wrap adm-dt-scroll">
            <DataTable
              columns={createColumns('VALID_COLLEGES')}
              data={(settings.VALID_COLLEGES || []).map((v: string) => ({ value: v }))}
              customStyles={customStyles}
              noHeader
            />
          </div>
        </section>

        <section className="card stack-md">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">Academic Terms</h3>
          </div>
          <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
            <input
              type="text"
              placeholder="New Term (e.g. Winter)"
              value={newTerm}
              onChange={e => setNewTerm(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}
            />
            <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_TERMS', newTerm, setNewTerm)}>
              <Plus size={15} /> Add
            </button>
          </div>
          <div className="adm-dt-wrap adm-dt-scroll">
            <DataTable
              columns={createColumns('VALID_TERMS')}
              data={(settings.VALID_TERMS || []).map((v: string) => ({ value: v }))}
              customStyles={customStyles}
              noHeader
            />
          </div>
        </section>

        <section className="card stack-md">
          <div className="card-header" style={{ marginBottom: 0 }}>
            <h3 className="card-title">Student Statuses</h3>
          </div>
          <div className="row-gap" style={{ flexWrap: 'nowrap' }}>
            <input
              type="text"
              placeholder="New Status (e.g. Graduated)"
              value={newStatus}
              onChange={e => setNewStatus(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}
            />
            <button type="button" className="btn-primary" onClick={() => handleAddLookup('VALID_STATUSES', newStatus, setNewStatus)}>
              <Plus size={15} /> Add
            </button>
          </div>
          <div className="adm-dt-wrap adm-dt-scroll">
            <DataTable
              columns={createColumns('VALID_STATUSES')}
              data={(settings.VALID_STATUSES || []).map((v: string) => ({ value: v }))}
              customStyles={customStyles}
              noHeader
            />
          </div>
        </section>
      </div>
    </div>
  );
}
