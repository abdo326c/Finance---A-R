import { api, BULK_TIMEOUT_MS } from './api';

export const ATTACHMENT_ACCEPT = '.pdf,.jpg,.jpeg,.png,.webp';
export const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
export const DIRECT_UPLOAD_THRESHOLD_BYTES = 4 * 1024 * 1024;
const ALLOWED_EXT_RE = /\.(pdf|jpe?g|png|webp)$/i;

export interface AttachmentUploadResult {
  id: number;
  size_bytes: number;
  original_size_bytes?: number;
}

export function validateAttachmentFile(file: File | null | undefined): string | null {
  if (!file) return 'Please select a file.';
  if (!ALLOWED_EXT_RE.test(file.name)) {
    return 'Unsupported file type. Please choose a PDF, JPG, PNG, or WebP file.';
  }
  if (file.size <= 0) return 'Selected file is empty.';
  if (file.size > MAX_ATTACHMENT_BYTES) {
    return 'File exceeds the 10 MB maximum upload limit.';
  }
  return null;
}

export function formatAttachmentBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export async function uploadStudentAttachment(opts: {
  studentId: number | string;
  file: File;
  category: string;
  referenceNo?: string | null;
  notes?: string | null;
}): Promise<AttachmentUploadResult> {
  const formData = new FormData();
  formData.append('file', opts.file);
  formData.append('category', opts.category);
  if (opts.referenceNo?.trim()) formData.append('reference_no', opts.referenceNo.trim());
  if (opts.notes?.trim()) formData.append('notes', opts.notes.trim());

  const res = await api.post<AttachmentUploadResult>(
    `/api/attachments/student/${opts.studentId}`,
    formData,
    { timeout: opts.file.size > DIRECT_UPLOAD_THRESHOLD_BYTES ? BULK_TIMEOUT_MS : 60_000 }
  );
  return res.data;
}
