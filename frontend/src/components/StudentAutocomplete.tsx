import { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { Search } from 'lucide-react';
import { api } from '../utils/api';
import { useLookups } from '../context/useLookups';
import { canAccessWorkspace, setActiveWorkspace, type WorkspaceId } from '../utils/workspace';
import './StudentAutocomplete.css';

export interface StudentOption {
  id: number;
  name: string;
  level?: string | null;
  college?: string | null;
  email: string;
  in_current_workspace?: boolean;
  other_workspace?: WorkspaceId | null;
}

interface StudentAutocompleteProps {
  value: string;
  onChange: (val: string) => void;
  onSelect?: (student: StudentOption) => void;
  placeholder?: string;
  required?: boolean;
  id?: string;
  className?: string;
}

export default function StudentAutocomplete({
  value,
  onChange,
  onSelect,
  placeholder = 'Search ID, Name, or Email...',
  required = false,
  id,
  className = '',
}: StudentAutocompleteProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const { refreshLookups } = useLookups();
  const [results, setResults] = useState<StudentOption[]>([]);
  const [open, setOpen] = useState(false);
  const [searching, setSearching] = useState(false);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const skipNextFetchRef = useRef(false);

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocClick);
    return () => document.removeEventListener('mousedown', onDocClick);
  }, []);

  useEffect(() => {
    if (skipNextFetchRef.current) {
      skipNextFetchRef.current = false;
      return;
    }
    const q = value.trim();
    if (q.length < 2) {
      return;
    }

    // Cancel the previous search when the text changes, so an older, slower answer
    // can never replace the results for what is typed now.
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setSearching(true);
      try {
        const res = await api.get<StudentOption[]>(
          `/api/lookups/students/search?q=${encodeURIComponent(q)}`,
          { signal: controller.signal }
        );
        setResults(res.data);
        setOpen(res.data.length > 0);
      } catch {
        if (!controller.signal.aborted) setResults([]);
      } finally {
        if (!controller.signal.aborted) setSearching(false);
      }
    }, 300);

    return () => {
      window.clearTimeout(timer);
      if (!controller.signal.aborted) {
        controller.abort();
        setSearching(false);
      }
    };
  }, [value]);

  const handleSelect = (student: StudentOption) => {
    skipNextFetchRef.current = true;
    setOpen(false);
    if (student.other_workspace && canAccessWorkspace(student.other_workspace)) {
      setActiveWorkspace(student.other_workspace);
      void refreshLookups();
      navigate(`${location.pathname}?sid=${encodeURIComponent(String(student.id))}`, { replace: true });
      return;
    }
    onChange(String(student.id));
    onSelect?.(student);
  };

  return (
    <div className="student-ac-wrapper" ref={wrapperRef}>
      <div className="student-ac-input-wrap">
        <span className="student-ac-icon">
          <Search size={15} />
        </span>
        <input
          id={id}
          type="text"
          className={`student-ac-input ${className}`}
          value={value}
          onChange={(e) => {
            const nextVal = e.target.value;
            if (nextVal.trim().length < 2) {
              setResults([]);
              setOpen(false);
            }
            onChange(nextVal);
          }}
          onFocus={() => {
            if (results.length > 0 && value.trim().length >= 2) setOpen(true);
          }}
          onKeyDown={(e) => {
            if (e.key === 'Escape') setOpen(false);
          }}
          placeholder={placeholder}
          required={required}
          autoComplete="off"
        />
        {searching && <span className="student-ac-spinner" aria-hidden="true" />}
      </div>

      {open && value.trim().length >= 2 && results.length > 0 && (
        <div className="student-ac-dropdown" role="listbox">
          {results.map((s) => {
            const targetWs = s.other_workspace;
            const allowedSwitch = targetWs ? canAccessWorkspace(targetWs) : true;
            return (
              <button
                key={s.id}
                type="button"
                className="student-ac-item"
                disabled={Boolean(targetWs && !allowedSwitch)}
                onClick={() => handleSelect(s)}
                title={
                  targetWs
                    ? allowedSwitch
                      ? `Registered in ${targetWs.toUpperCase()} — click to switch to ${targetWs.toUpperCase()} and open student`
                      : `Registered in ${targetWs.toUpperCase()} only (you do not have ${targetWs.toUpperCase()} access)`
                    : undefined
                }
              >
                <span className="student-ac-main" style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
                  <span>{s.id} — {s.name}</span>
                  {s.level && (
                    <span className={`badge ${s.level === 'PG' ? 'badge-warning' : 'badge-info'}`}>{s.level}</span>
                  )}
                  {targetWs && (
                    <span className="badge badge-warning">
                      {allowedSwitch ? `Switch to ${targetWs.toUpperCase()} →` : `${targetWs.toUpperCase()} Only`}
                    </span>
                  )}
                </span>
                <span className="student-ac-sub">{s.email}</span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
