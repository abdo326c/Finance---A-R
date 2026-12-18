import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Download,
  Eye,
  FileText,
  Image as ImageIcon,
  Paperclip,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../utils/api';
import { getApiErrorMessage } from '../utils/apiError';
import {
  ATTACHMENT_ACCEPT,
  formatAttachmentBytes,
  uploadStudentAttachment,
  validateAttachmentFile,
} from '../utils/attachments';
import { useToast } from '../context/useToast';
import './StudentAttachments.css';

export interface StudentAttachmentItem {
  id: number;
  student_id: number;
  category: string;
  reference_no: string | null;
  original_filename: string;
  content_type: string;
  size_bytes: number;
  notes: string | null;
  uploaded_by: string | null;
  created_at: string | null;
}

interface AttachmentListResponse {
  configured: boolean;
  items: StudentAttachmentItem[];
  total_bytes: number;
}

interface StudentAttachmentsProps {
  studentId: number;
  canEdit: boolean;
  onCountChange?: (count: number) => void;
}

const CATEGORIES = [
  'Profile Document',
  'Scholarship',
  'Invoice',
  'Payment Receipt',
  'Clearance',
  'ID / Document',
  'Other',
] as const;

function formatDate(raw: string | null): string {
  if (!raw) return '—';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw.slice(0, 10);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

export default function StudentAttachments({ studentId, canEdit, onCountChange }: StudentAttachmentsProps) {
  const { toast, confirm } = useToast();
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [loading, setLoading] = useState(true);
  const [configured, setConfigured] = useState(true);
  const [items, setItems] = useState<StudentAttachmentItem[]>([]);
  const [totalBytes, setTotalBytes] = useState(0);
  const [filterCategory, setFilterCategory] = useState<string>('All');

  // Upload form state
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [notes, setNotes] = useState('');
  const [uploading, setUploading] = useState(false);
  const [dragOver, setDragOver] = useState(false);

  // Action & preview state
  const [busyId, setBusyId] = useState<number | null>(null);
  const [preview, setPreview] = useState<{ url: string; name: string; contentType: string } | null>(null);

  const revokePreview = useCallback((current: { url: string } | null) => {
    if (current?.url) {
      window.URL.revokeObjectURL(current.url);
    }
  }, []);

  useEffect(() => {
    return () => {
      revokePreview(preview);
    };
  }, [preview, revokePreview]);

  const loadAttachments = useCallback(async () => {
    try {
      // The spinner is switched on when the student changes (below); refreshes
      // after an upload or delete just update the list in place.
      const res = await api.get<AttachmentListResponse>(`/api/attachments/student/${studentId}`);
      setConfigured(res.data.configured);
      setItems(res.data.items);
      setTotalBytes(res.data.total_bytes || 0);
      onCountChange?.(res.data.items.length);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to load student attachments.'));
    } finally {
      setLoading(false);
    }
  }, [studentId, onCountChange, toast]);

  // A different student clears the form while rendering, not in an effect
  // (react.dev: "adjusting some state when a prop changes").
  const [formStudentId, setFormStudentId] = useState(studentId);
  if (formStudentId !== studentId) {
    setFormStudentId(studentId);
    setFilterCategory('All');
    setSelectedFile(null);
    setNotes('');
    setLoading(true);
  }

  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const res = await api.get<AttachmentListResponse>(`/api/attachments/student/${studentId}`);
        if (!active) return; // a newer student was opened meanwhile
        setConfigured(res.data.configured);
        setItems(res.data.items);
        setTotalBytes(res.data.total_bytes || 0);
        onCountChange?.(res.data.items.length);
      } catch (err: unknown) {
        if (active) toast.error(getApiErrorMessage(err, 'Failed to load student attachments.'));
      } finally {
        if (active) setLoading(false);
      }
    };
    void load();
    return () => {
      active = false;
    };
  }, [studentId, onCountChange, toast]);

  const presentCategories = useMemo(() => {
    const set = new Set(items.map((item) => item.category));
    return ['All', ...CATEGORIES.filter((c) => set.has(c))];
  }, [items]);

  const filteredItems = useMemo(() => {
    if (filterCategory === 'All') return items;
    return items.filter((item) => item.category === filterCategory);
  }, [items, filterCategory]);

  const validateAndPickFile = (file: File | undefined | null) => {
    if (!file) return;
    const err = validateAttachmentFile(file);
    if (err) {
      toast.warning(err);
      return;
    }
    setSelectedFile(file);
  };

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedFile) {
      toast.warning('Please select a file to upload.');
      return;
    }

    try {
      setUploading(true);
      const data = await uploadStudentAttachment({
        studentId,
        file: selectedFile,
        category: 'Profile Document',
        notes,
      });
      const orig = data.original_size_bytes;
      const saved = data.size_bytes;
      if (orig && saved && orig > saved) {
        toast.success(`Uploaded ${selectedFile.name} (compressed from ${formatAttachmentBytes(orig)} to ${formatAttachmentBytes(saved)})`);
      } else {
        toast.success(`Uploaded ${selectedFile.name}`);
      }
      setSelectedFile(null);
      setNotes('');
      if (fileInputRef.current) fileInputRef.current.value = '';
      await loadAttachments();
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to upload attachment.'));
    } finally {
      setUploading(false);
    }
  };

  const handlePreview = async (item: StudentAttachmentItem) => {
    try {
      setBusyId(item.id);
      const res = await api.get<Blob>(`/api/attachments/${item.id}/file`, {
        responseType: 'blob',
      });
      const blob = new Blob([res.data], { type: item.content_type || 'application/octet-stream' });
      const url = window.URL.createObjectURL(blob);
      if (item.content_type.startsWith('image/')) {
        setPreview((prev) => {
          revokePreview(prev);
          return { url, name: item.original_filename, contentType: item.content_type };
        });
      } else {
        const opened = window.open(url, '_blank', 'noopener,noreferrer');
        if (!opened) {
          const a = document.createElement('a');
          a.href = url;
          a.download = item.original_filename;
          a.click();
        }
        window.setTimeout(() => window.URL.revokeObjectURL(url), 60_000);
      }
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Unable to open attachment.'));
    } finally {
      setBusyId(null);
    }
  };

  const handleDownload = async (item: StudentAttachmentItem) => {
    try {
      setBusyId(item.id);
      const res = await api.get<Blob>(`/api/attachments/${item.id}/file`, {
        params: { download: true },
        responseType: 'blob',
      });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const a = document.createElement('a');
      a.href = url;
      a.download = item.original_filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => window.URL.revokeObjectURL(url), 10_000);
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to download attachment.'));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (item: StudentAttachmentItem) => {
    const ok = await confirm({
      title: 'Delete attachment?',
      message: `Delete "${item.original_filename}"? This removes the file from storage and cannot be undone.`,
      confirmLabel: 'Delete',
      variant: 'danger',
    });
    if (!ok) return;
    try {
      setBusyId(item.id);
      await api.delete(`/api/attachments/${item.id}`);
      toast.success(`Deleted ${item.original_filename}`);
      await loadAttachments();
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, 'Failed to delete attachment.'));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="stack-md animate-fade-in">
      {!configured && (
        <div className="alert alert-warning" style={{ marginBottom: 0 }}>
          <div className="alert-body">
            <AlertTriangle size={18} />
            <div>
              <strong>Cloudflare R2 Storage Not Configured</strong>
              <div>
                Add <code>R2_ACCOUNT_ID</code>, <code>R2_ACCESS_KEY_ID</code>,{' '}
                <code>R2_SECRET_ACCESS_KEY</code>, and <code>R2_BUCKET_NAME</code> to your backend
                environment to enable uploading and viewing attachments.
              </div>
            </div>
          </div>
        </div>
      )}

      {canEdit && configured && (
        <form className="exp-dossier att-upload-card" onSubmit={handleUpload}>
          <div className="att-upload-head">
            <h3 className="exp-tile-title" style={{ margin: 0 }}>
              <Upload size={13} /> Upload Document
            </h3>
            <span className="text-muted" style={{ fontSize: '0.78rem' }}>
              PDF, JPG, PNG, WebP · Max 10 MB · PDFs &amp; photos are automatically compressed
            </span>
          </div>

          <div
            className={`att-dropzone ${dragOver ? 'is-dragover' : ''} ${selectedFile ? 'has-file' : ''}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              validateAndPickFile(e.dataTransfer.files?.[0]);
            }}
            onClick={() => fileInputRef.current?.click()}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                fileInputRef.current?.click();
              }
            }}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept={ATTACHMENT_ACCEPT}
              style={{ display: 'none' }}
              onChange={(e) => validateAndPickFile(e.target.files?.[0])}
            />
            {selectedFile ? (
              <div className="att-selected-file">
                <Paperclip size={16} />
                <strong>{selectedFile.name}</strong>
                <span className="text-muted numeric">({formatAttachmentBytes(selectedFile.size)})</span>
                <button
                  type="button"
                  className="btn-ghost btn-sm"
                  onClick={(e) => {
                    e.stopPropagation();
                    setSelectedFile(null);
                    if (fileInputRef.current) fileInputRef.current.value = '';
                  }}
                >
                  Clear
                </button>
              </div>
            ) : (
              <div className="att-dropzone-prompt">
                <Upload size={18} />
                <span>
                  Drag &amp; drop a student document here, or <strong>browse files</strong>
                </span>
              </div>
            )}
          </div>

          <div className="att-form-grid">
            <div className="form-group att-notes-field">
              <label htmlFor={`att-notes-${studentId}`}>Document Description / Notes (Optional)</label>
              <input
                id={`att-notes-${studentId}`}
                type="text"
                placeholder="e.g. National ID copy, clearance letter, medical excuse..."
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                maxLength={500}
              />
            </div>
            <div className="att-submit-wrap">
              <button
                type="submit"
                className="btn-primary"
                disabled={uploading || !selectedFile}
              >
                <Upload size={14} /> {uploading ? 'Uploading...' : 'Upload'}
              </button>
            </div>
          </div>
        </form>
      )}

      <div className="ledger-sheet">
        <div className="ledger-telemetry">
          <div className="telemetry-metrics">
            <div className="telemetry-metric">
              <span className="telemetry-label">Attachments</span>
              <span className="telemetry-value numeric">{items.length}</span>
            </div>
            <div className="telemetry-metric">
              <span className="telemetry-label">Storage Used</span>
              <span className="telemetry-value numeric">{formatAttachmentBytes(totalBytes)}</span>
            </div>
          </div>
          {presentCategories.length > 2 && (
            <div className="att-filter-pills">
              {presentCategories.map((cat) => (
                <button
                  key={cat}
                  type="button"
                  className={`att-filter-pill ${filterCategory === cat ? 'active' : ''}`}
                  onClick={() => setFilterCategory(cat)}
                >
                  {cat}
                </button>
              ))}
            </div>
          )}
        </div>

        {loading ? (
          <p className="text-muted" style={{ padding: '20px' }}>
            Loading attachments...
          </p>
        ) : filteredItems.length === 0 ? (
          <p className="text-muted" style={{ padding: '20px' }}>
            {items.length === 0
              ? 'No attachments uploaded for this student yet.'
              : `No attachments in "${filterCategory}".`}
          </p>
        ) : (
          <div className="table-wrapper">
            <table className="data-table">
              <thead>
                <tr>
                  <th>File</th>
                  <th>Category</th>
                  <th>Ref No</th>
                  <th>Notes</th>
                  <th className="num-col">Size</th>
                  <th>Uploaded</th>
                  <th style={{ textAlign: 'right' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {filteredItems.map((item) => {
                  const isImage = item.content_type.startsWith('image/');
                  const isBusy = busyId === item.id;
                  return (
                    <tr key={item.id}>
                      <td>
                        <div className="att-file-cell">
                          {isImage ? <ImageIcon size={15} /> : <FileText size={15} />}
                          <span className="att-file-name" title={item.original_filename}>
                            {item.original_filename}
                          </span>
                        </div>
                      </td>
                      <td>
                        <span className="badge badge-neutral">{item.category}</span>
                      </td>
                      <td className="numeric">
                        {item.reference_no ? (
                          <span className="badge badge-info">{item.reference_no}</span>
                        ) : (
                          '—'
                        )}
                      </td>
                      <td className="att-notes-cell">{item.notes || '—'}</td>
                      <td className="num-col numeric">{formatAttachmentBytes(item.size_bytes)}</td>
                      <td>
                        <div>{formatDate(item.created_at)}</div>
                        {item.uploaded_by && (
                          <div className="text-muted" style={{ fontSize: '0.74rem' }}>
                            {item.uploaded_by}
                          </div>
                        )}
                      </td>
                      <td>
                        <div className="att-actions">
                          <button
                            type="button"
                            className="btn-icon"
                            title="Preview"
                            disabled={isBusy}
                            onClick={() => void handlePreview(item)}
                          >
                            <Eye size={14} />
                          </button>
                          <button
                            type="button"
                            className="btn-icon"
                            title="Download"
                            disabled={isBusy}
                            onClick={() => void handleDownload(item)}
                          >
                            <Download size={14} />
                          </button>
                          {canEdit && (
                            <button
                              type="button"
                              className="btn-icon btn-icon-danger"
                              title="Delete"
                              disabled={isBusy}
                              onClick={() => void handleDelete(item)}
                            >
                              <Trash2 size={14} />
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {preview && (
        <div
          className="att-modal-backdrop"
          onClick={() => {
            revokePreview(preview);
            setPreview(null);
          }}
          role="dialog"
          aria-modal="true"
          aria-label={preview.name}
        >
          <div className="att-modal-card" onClick={(e) => e.stopPropagation()}>
            <div className="att-modal-head">
              <strong>{preview.name}</strong>
              <button
                type="button"
                className="btn-icon"
                aria-label="Close preview"
                onClick={() => {
                  revokePreview(preview);
                  setPreview(null);
                }}
              >
                <X size={16} />
              </button>
            </div>
            <div className="att-modal-body">
              <img src={preview.url} alt={preview.name} className="att-preview-img" />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
