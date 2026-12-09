import * as XLSX from 'xlsx';
import { describe, expect, it, vi } from 'vitest';
import { downloadRowsAsExcel } from './exportExcel';

// Keep the real library, but don't trigger a browser download.
vi.mock('xlsx', async importOriginal => ({ ...(await importOriginal<typeof import('xlsx')>()), writeFile: vi.fn() }));

describe('downloadRowsAsExcel', () => {
  it('writes a workbook that reads back with the same rows', () => {
    const writeFile = vi.mocked(XLSX.writeFile);
    const rows = [
      { 'Student ID': 261000001, Name: 'Test Student', Amount: 1250.5 },
      { 'Student ID': 261000002, Name: 'طالب', Amount: 0 },
    ];
    downloadRowsAsExcel(rows, 'report', 'Rows');

    expect(writeFile).toHaveBeenCalledTimes(1);
    const [workbook, filename] = writeFile.mock.calls[0];
    expect(filename).toBe('report.xlsx');
    const bytes = XLSX.write(workbook, { type: 'array', bookType: 'xlsx' });
    const back = XLSX.read(bytes, { type: 'array' });
    expect(back.SheetNames).toEqual(['Rows']);
    expect(XLSX.utils.sheet_to_json(back.Sheets.Rows)).toEqual(rows);
  });
});
