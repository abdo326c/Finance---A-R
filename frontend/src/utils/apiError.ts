import axios from 'axios';

interface StructuredErrorDetail {
  message?: string;
  rejected_rows?: Array<Record<string, unknown>>;
}

export function getApiErrorMessage(err: unknown, fallback = 'An error occurred'): string {
  if (axios.isAxiosError(err)) {
    const detail = (err.response?.data as { detail?: string | StructuredErrorDetail } | undefined)?.detail;
    if (typeof detail === 'string' && detail) return detail;
    if (detail && typeof detail === 'object' && typeof detail.message === 'string' && detail.message) {
      return detail.message;
    }
  }
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

export function getApiRejectedRows(err: unknown): Array<Record<string, unknown>> {
  if (axios.isAxiosError(err)) {
    const detail = (err.response?.data as { detail?: string | StructuredErrorDetail } | undefined)?.detail;
    if (detail && typeof detail === 'object' && Array.isArray(detail.rejected_rows)) {
      return detail.rejected_rows;
    }
  }
  return [];
}
