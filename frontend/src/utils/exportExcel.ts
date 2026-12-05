import * as XLSX from 'xlsx';

export function downloadRowsAsExcel(
  rows: Array<Record<string, unknown>>,
  filename: string,
  sheetName = 'Failed_Rows'
): void {
  if (!rows.length) return;
  const worksheet = XLSX.utils.json_to_sheet(rows);
  const workbook = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(workbook, worksheet, sheetName);
  XLSX.writeFile(
    workbook,
    filename.endsWith('.xlsx') ? filename : `${filename}.xlsx`,
    { compression: true, bookSST: true }
  );
}
