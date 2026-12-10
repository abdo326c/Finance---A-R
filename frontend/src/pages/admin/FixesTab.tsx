import React from 'react';
import { Users, Wrench, Upload, Sparkles, Percent, Download } from 'lucide-react';
import { api } from '../../utils/api';
import { useToast } from '../../context/useToast';
import { getApiErrorMessage } from '../../utils/apiError';

/** Admin → Database Fixes: one-off data clean-ups and the D365 dimensions upload. */
export default function FixesTab() {
  const { toast, confirm } = useToast();
  const runFix = async (endpoint: string) => {
    try {
      const res = await api.post(`/api/admin/fixes/${endpoint}`, {});
      toast.success(res.data.message);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, 'Fix failed'));
    }
  };

  const handleBulkDimensions = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    
    const formData = new FormData();
    formData.append('file', file);
    
    try {
      const res = await api.post('/api/admin/fixes/bulk-dimensions', formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      toast.success(res.data.message);
    } catch (e: unknown) {
      toast.error(getApiErrorMessage(e, "Failed to upload file"));
    } finally {
      e.target.value = '';
    }
  };

  const handleDownloadTemplate = async () => {
    try {
      const response = await api.get('/api/admin/fixes/template', {
        responseType: 'blob'
      });
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', 'D365_Students_Dimensions_Template.xlsx');
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch {
      toast.error("Failed to download template");
    }
  };

  return (
    <div className="stack-md animate-fade-in">
      <div className="card stack-sm">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Users size={17} className="text-primary" /> Deduplicate Student Master (Sync to Fawry)</h3>
          <button
            type="button"
            className="btn-primary btn-sm"
            onClick={async () => {
              const ok = await confirm({
                title: 'Deduplicate Student Master?',
                message: 'This will copy any Finance-A/R-only students into Student Payments Database student_master and remove duplicated name, email, phone, and college columns from the Finance A/R database.',
                confirmLabel: 'Deduplicate Now',
                variant: 'primary',
              });
              if (ok) void runFix('deduplicate-students');
            }}
          >
            Deduplicate Now
          </button>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Pushes any Finance-A/R-only student identities to Student Payments Database&apos;s <code>student_master</code> table, then clears duplicated identity columns locally so Student Payments Database remains the single source of truth.
        </p>
      </div>

      <div className="card stack-sm">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Sparkles size={17} className="text-primary" /> College Name Normalisation</h3>
          <button type="button" className="btn-primary btn-sm" onClick={() => runFix('college-names')}>Run Fix</button>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Strips whitespace and uppercases all college codes in the students table.
        </p>
      </div>

      <div className="card stack-sm">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Percent size={17} className="text-primary" /> Scholarship Percentage Normalisation</h3>
          <button type="button" className="btn-primary btn-sm" onClick={() => runFix('scholarships')}>Normalise Percentages</button>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Converts any percentage stored as a decimal (0.60 &rarr; 60.0) to 0&ndash;100 format.
        </p>
      </div>

      <div className="card stack-md">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <h3 className="card-title"><Wrench size={17} className="text-primary" /> Bulk Update: Financial Dimensions (D365)</h3>
          <button type="button" className="btn-secondary btn-sm" onClick={handleDownloadTemplate}>
            <Download size={14} /> Download Verified Template
          </button>
        </div>
        <p className="text-muted" style={{ margin: 0, fontSize: '0.875rem' }}>
          Download the verified Excel template, fill your data, and upload it back to sync with the database.
        </p>

        <label htmlFor="dim-upload" className="dropzone">
          <input
            type="file"
            id="dim-upload"
            accept=".xlsx"
            className="dropzone-input"
            onChange={handleBulkDimensions}
          />
          <Upload size={22} />
          <span className="dropzone-title">Click to Browse Excel File (.xlsx)</span>
          <span className="dropzone-sub">Data will be processed and saved automatically</span>
        </label>
      </div>
    </div>
  );
}
