import type { ProgramOption } from '../context/useLookups';

interface ProgramSelectProps {
  id?: string;
  programs: ProgramOption[];
  value: string;
  /** The chosen name, and its entry on the clean list (undefined when it is not on it). */
  onChange: (name: string, program: ProgramOption | undefined) => void;
}

/** The clean program list, by level. A saved name that is not on the list can still be kept. */
export default function ProgramSelect({ id, programs, value, onChange }: ProgramSelectProps) {
  const groups = [
    { label: 'Undergraduate (UG)', items: programs.filter(p => p.level === 'UG') },
    { label: 'Postgraduate (PG)', items: programs.filter(p => p.level === 'PG') },
  ].filter(g => g.items.length > 0);
  const isUnknown = Boolean(value) && !programs.some(p => p.name === value);

  return (
    <select id={id} value={value} onChange={e => onChange(e.target.value, programs.find(p => p.name === e.target.value))}>
      <option value="">-- Not recorded --</option>
      {groups.map(g => (
        <optgroup key={g.label} label={g.label}>
          {g.items.map(p => <option key={p.name} value={p.name}>{p.name}</option>)}
        </optgroup>
      ))}
      {isUnknown && (
        <optgroup label="Not on the clean list">
          <option value={value}>{value}</option>
        </optgroup>
      )}
    </select>
  );
}
