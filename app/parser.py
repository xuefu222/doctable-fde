"""Real enterprise PDF/TXT/MD document parser and Excel/CSV table parser with page & row anchors."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
from typing import Any

import openpyxl
import pymupdf


@dataclass
class DocChunk:
    chunk_id: str
    doc_name: str
    page: int
    section: str
    scope: str
    text: str


@dataclass
class TableData:
    table_id: str
    file_name: str
    sheet_name: str
    scope: str
    headers: list[str]
    rows: list[dict[str, Any]]  # Each row includes __row_no__ (Excel 1-based row number, data starts at 2)


def _clean_header(raw: Any, idx: int) -> str:
    txt = str(raw).strip() if raw is not None else ''
    safe = re.sub(r'[^a-zA-Z0-9_\u4e00-\u9fff]+', '_', txt).strip('_').lower()
    return safe or f'col_{idx + 1}'


def parse_pdf_bytes(file_name: str, raw: bytes, scope: str = 'contract') -> list[DocChunk]:
    """Parse multi-page PDF preserving exact page numbers and paragraph anchors (P{page}#{idx})."""
    chunks: list[DocChunk] = []
    with pymupdf.open(stream=raw, filetype='pdf') as doc:
        for page_idx, page in enumerate(doc, start=1):
            text = page.get_text('text').strip()
            if not text:
                continue
            # Split into logical paragraphs/sections while keeping <= 1100 char windows
            paragraphs = [p.strip() for p in re.split(r'\n{2,}', text) if p.strip()]
            buf: list[str] = []
            buf_len = 0
            part_no = 0
            for para in paragraphs:
                if buf and buf_len + len(para) > 1000:
                    part_no += 1
                    merged = '\n'.join(buf)
                    section = merged.splitlines()[0][:80]
                    chunks.append(DocChunk(f'{file_name}:P{page_idx}#{part_no}', file_name, page_idx, section, scope, merged))
                    buf, buf_len = [], 0
                buf.append(para)
                buf_len += len(para)
            if buf:
                part_no += 1
                merged = '\n'.join(buf)
                section = merged.splitlines()[0][:80]
                chunks.append(DocChunk(f'{file_name}:P{page_idx}#{part_no}', file_name, page_idx, section, scope, merged))
    return chunks


def parse_text_bytes(file_name: str, raw: bytes, scope: str = 'public') -> list[DocChunk]:
    text = raw.decode('utf-8', errors='replace').strip()
    if not text:
        return []
    chunks: list[DocChunk] = []
    step = 900
    for idx, start in enumerate(range(0, len(text), step), start=1):
        seg = text[start : start + 1100].strip()
        if seg:
            section = seg.splitlines()[0][:80]
            chunks.append(DocChunk(f'{file_name}:P1#{idx}', file_name, 1, section, scope, seg))
    return chunks


def parse_excel_bytes(file_name: str, raw: bytes, default_scope: str = 'purchasing') -> list[TableData]:
    """Parse all worksheets in an .xlsx workbook with exact Excel row indices (X2, X3, ...)."""
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    tables: list[TableData] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            all_rows = list(ws.values)
            if not all_rows:
                continue
            headers = [_clean_header(h, i) for i, h in enumerate(all_rows[0])]
            parsed_rows: list[dict[str, Any]] = []
            for row_no, vals in enumerate(all_rows[1:], start=2):
                if all(v is None or str(v).strip() == '' for v in vals):
                    continue
                rec = {'__row_no__': row_no, '__row_ref__': f'X{row_no}'}
                for h, v in zip(headers, vals):
                    rec[h] = v.isoformat() if hasattr(v, 'isoformat') else v
                parsed_rows.append(rec)
            # Infer narrower scope if sheet explicitly carries salary/personal register
            low = sheet_name.lower()
            sheet_scope = 'salary' if 'salary' in low or 'payroll' in low else ('personal' if 'pii' in low or 'personal' in low else default_scope)
            tid = re.sub(r'[^a-zA-Z0-9_]', '_', f'{Path(file_name).stem}_{sheet_name}').lower()
            tables.append(TableData(tid, file_name, sheet_name, sheet_scope, headers, parsed_rows))
    finally:
        wb.close()
    return tables


def parse_csv_bytes(file_name: str, raw: bytes, default_scope: str = 'purchasing') -> list[TableData]:
    text = raw.decode('utf-8-sig', errors='replace')
    reader = csv.reader(io.StringIO(text))
    all_rows = list(reader)
    if not all_rows:
        return []
    headers = [_clean_header(h, i) for i, h in enumerate(all_rows[0])]
    parsed_rows: list[dict[str, Any]] = []
    for row_no, vals in enumerate(all_rows[1:], start=2):
        if all(not str(v).strip() for v in vals):
            continue
        rec: dict[str, Any] = {'__row_no__': row_no, '__row_ref__': f'X{row_no}'}
        for h, v in zip(headers, vals):
            s = v.strip()
            try:
                if re.fullmatch(r'[-+]?\d+', s):
                    rec[h] = int(s)
                elif re.fullmatch(r'[-+]?\d+\.\d+', s):
                    rec[h] = float(s)
                else:
                    rec[h] = s
            except ValueError:
                rec[h] = s
        parsed_rows.append(rec)
    tid = re.sub(r'[^a-zA-Z0-9_]', '_', Path(file_name).stem).lower()
    return [TableData(tid, file_name, 'csv', default_scope, headers, parsed_rows)]
