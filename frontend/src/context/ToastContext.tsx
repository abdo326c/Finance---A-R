import React, { useState, useCallback, useMemo, useEffect } from 'react';
import { CheckCircle2, AlertTriangle, Info, X } from 'lucide-react';
import { ToastContext, type ConfirmOptions, type ToastVariant } from './useToast';
import '../components/Toast.css';

interface ToastItem {
  id: number;
  message: string;
  variant: ToastVariant;
}

interface PendingConfirm {
  options: ConfirmOptions;
  resolve: (value: boolean) => void;
}

let nextToastId = 1;

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(null);

  const dismiss = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const pushToast = useCallback((message: string, variant: ToastVariant) => {
    const id = nextToastId++;
    setToasts((prev) => [...prev.slice(-3), { id, message, variant }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 4500);
  }, []);

  const toast = useMemo(
    () => ({
      success: (msg: string) => pushToast(msg, 'success'),
      error: (msg: string) => pushToast(msg, 'error'),
      info: (msg: string) => pushToast(msg, 'info'),
      warning: (msg: string) => pushToast(msg, 'warning'),
    }),
    [pushToast]
  );

  const confirm = useCallback((options: ConfirmOptions) => {
    return new Promise<boolean>((resolve) => {
      setPendingConfirm({ options, resolve });
    });
  }, []);

  const handleConfirmChoice = useCallback(
    (result: boolean) => {
      if (!pendingConfirm) return;
      pendingConfirm.resolve(result);
      setPendingConfirm(null);
    },
    [pendingConfirm]
  );

  useEffect(() => {
    if (!pendingConfirm) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        handleConfirmChoice(false);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [pendingConfirm, handleConfirmChoice]);

  const value = useMemo(() => ({ toast, confirm }), [toast, confirm]);

  return (
    <ToastContext.Provider value={value}>
      {children}

      <div className="toast-stack" aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`toast-item ${t.variant}`} role="status">
            <span className="toast-icon">
              {t.variant === 'success' && <CheckCircle2 size={18} />}
              {t.variant === 'error' && <AlertTriangle size={18} />}
              {t.variant === 'warning' && <AlertTriangle size={18} />}
              {t.variant === 'info' && <Info size={18} />}
            </span>
            <span className="toast-message">{t.message}</span>
            <button
              type="button"
              className="toast-close"
              onClick={() => dismiss(t.id)}
              aria-label="Dismiss notification"
            >
              <X size={15} />
            </button>
          </div>
        ))}
      </div>

      {pendingConfirm && (
        <div
          className="confirm-backdrop"
          onClick={() => handleConfirmChoice(false)}
          role="dialog"
          aria-modal="true"
        >
          <div className="confirm-modal" onClick={(e) => e.stopPropagation()}>
            <div className="confirm-header">
              <div className={`confirm-badge ${pendingConfirm.options.variant === 'danger' ? 'danger' : 'primary'}`}>
                <AlertTriangle size={20} />
              </div>
              <h3>{pendingConfirm.options.title}</h3>
            </div>
            <p className="confirm-message">{pendingConfirm.options.message}</p>
            <div className="confirm-actions">
              <button
                type="button"
                className="btn-secondary"
                onClick={() => handleConfirmChoice(false)}
              >
                {pendingConfirm.options.cancelLabel || 'Cancel'}
              </button>
              <button
                type="button"
                className={pendingConfirm.options.variant === 'danger' ? 'btn-danger' : 'btn-primary'}
                onClick={() => handleConfirmChoice(true)}
                autoFocus
              >
                {pendingConfirm.options.confirmLabel || 'Confirm'}
              </button>
            </div>
          </div>
        </div>
      )}
    </ToastContext.Provider>
  );
}
