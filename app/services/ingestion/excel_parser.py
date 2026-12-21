from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

_FOOTER_PATTERN = re.compile(
    r"^\s*(grand\s+total|sub\s*-?\s*total|total|sum|average|avg|count|notes?:)\b",
    re.IGNORECASE,
)


@dataclass
class ParsedSheet:
    """Raw extracted tabular grid from a single Excel sheet or CSV file."""

    sheet_id: str
    source_file: str
    sheet_name: str
    headers: list[str]
    rows: list[list[Any]]
    header_row_index: int
    footer_rows_stripped: int = 0


def _score_header_row(row: list[Any]) -> float:
    """Score a candidate header row by non-null density, string ratio, and uniqueness."""
    if not row:
        return 0.0
    non_null = [cell for cell in row if cell is not None and str(cell).strip() != ""]
    if len(non_null) < 2:
        return 0.0

    non_null_ratio = len(non_null) / len(row)
    string_cells = [c for c in non_null if isinstance(c, str) and not c.strip().isdigit()]
    string_ratio = len(string_cells) / len(non_null)
    unique_ratio = len({str(c).strip().lower() for c in non_null}) / len(non_null)

    return (non_null_ratio * 0.45) + (string_ratio * 0.35) + (unique_ratio * 0.20)


def _detect_header_row(grid: list[list[Any]], scan_limit: int = 20) -> int:
    best_idx = 0
    best_score = -1.0
    for idx, row in enumerate(grid[:scan_limit]):
        score = _score_header_row(row)
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _trim_empty_columns(
    headers: list[Any], rows: list[list[Any]]
) -> tuple[list[str], list[list[Any]]]:
    """Drop columns that have no header and are 100% empty across all rows."""
    keep_indices: list[int] = []
    for col_idx, header in enumerate(headers):
        has_header = header is not None and str(header).strip() != ""
        has_data = any(
            col_idx < len(r) and r[col_idx] is not None and str(r[col_idx]).strip() != ""
            for r in rows
        )
        if has_header or has_data:
            keep_indices.append(col_idx)

    clean_headers = [
        str(headers[i]).strip() if headers[i] is not None and str(headers[i]).strip() else f"column_{i + 1}"
        for i in keep_indices
    ]
    clean_rows = [
        [r[i] if i < len(r) else None for i in keep_indices]
        for r in rows
    ]
    return clean_headers, clean_rows


def _strip_footer_rows(rows: list[list[Any]]) -> tuple[list[list[Any]], int]:
    """Strip trailing blank rows and summary/total footer rows."""
    stripped = 0
    end = len(rows)
    while end > 0:
        row = rows[end - 1]
        non_null = [c for c in row if c is not None and str(c).strip() != ""]
        if not non_null:
            end -= 1
            continue
        first_val = str(non_null[0]).strip()
        if _FOOTER_PATTERN.match(first_val):
            end -= 1
            stripped += 1
            continue
        break
    return rows[:end], stripped


def _parse_grid(
    grid: list[list[Any]],
    *,
    sheet_id: str,
    source_file: str,
    sheet_name: str,
) -> ParsedSheet | None:
    non_empty_rows = [
        row for row in grid if any(c is not None and str(c).strip() != "" for c in row)
    ]
    if len(non_empty_rows) < 2:
        return None

    header_idx = _detect_header_row(non_empty_rows)
    raw_headers = non_empty_rows[header_idx]
    data_rows = non_empty_rows[header_idx + 1 :]

    data_rows, footer_stripped = _strip_footer_rows(data_rows)
    if not data_rows:
        return None

    headers, rows = _trim_empty_columns(raw_headers, data_rows)
    if not headers or not rows:
        return None

    return ParsedSheet(
        sheet_id=sheet_id,
        source_file=source_file,
        sheet_name=sheet_name,
        headers=headers,
        rows=rows,
        header_row_index=header_idx,
        footer_rows_stripped=footer_stripped,
    )


def parse_excel_bytes(
    content: bytes,
    filename: str,
    *,
    file_index: int = 0,
) -> list[ParsedSheet]:
    """Parse all non-empty sheets of an Excel workbook, unmerging merged cells first."""
    wb = load_workbook(io.BytesIO(content), data_only=True)
    parsed: list[ParsedSheet] = []

    for sheet_idx, sheet_name in enumerate(wb.sheetnames):
        ws = wb[sheet_name]

        # Unmerge and forward-fill merged ranges so headers/categories aren't lost.
        merged_ranges = list(ws.merged_cells.ranges)
        for cell_range in merged_ranges:
            top_left_val = ws.cell(cell_range.min_row, cell_range.min_col).value
            ws.unmerge_cells(str(cell_range))
            for r in range(cell_range.min_row, cell_range.max_row + 1):
                for c in range(cell_range.min_col, cell_range.max_col + 1):
                    ws.cell(r, c).value = top_left_val

        grid = [list(row) for row in ws.iter_rows(values_only=True)]
        sheet_id = f"f{file_index}_s{sheet_idx}_{re.sub(r'[^a-zA-Z0-9]+', '_', sheet_name).strip('_').lower() or 'sheet'}"
        sheet = _parse_grid(
            grid,
            sheet_id=sheet_id,
            source_file=filename,
            sheet_name=sheet_name,
        )
        if sheet is not None:
            parsed.append(sheet)

    wb.close()
    return parsed


def parse_csv_bytes(
    content: bytes,
    filename: str,
    *,
    file_index: int = 0,
) -> list[ParsedSheet]:
    """Parse a CSV/TSV file into a single ParsedSheet."""
    text_data = content.decode("utf-8-sig", errors="replace")
    sample = text_data[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(io.StringIO(text_data), dialect=dialect)
    grid = [list(row) for row in reader]
    stem = Path(filename).stem
    sheet_id = f"f{file_index}_s0_{re.sub(r'[^a-zA-Z0-9]+', '_', stem).strip('_').lower() or 'csv'}"
    sheet = _parse_grid(
        grid,
        sheet_id=sheet_id,
        source_file=filename,
        sheet_name=stem,
    )
    return [sheet] if sheet is not None else []


def parse_uploaded_file(
    content: bytes,
    filename: str,
    *,
    file_index: int = 0,
) -> list[ParsedSheet]:
    """Dispatch uploaded file bytes to the appropriate Excel or CSV parser."""
    ext = Path(filename).suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        return parse_excel_bytes(content, filename, file_index=file_index)
    if ext in (".csv", ".tsv"):
        return parse_csv_bytes(content, filename, file_index=file_index)
    if ext == ".xml":
        from app.services.ingestion.tally_xml_parser import parse_tally_xml_bytes
        return parse_tally_xml_bytes(content, filename, file_index=file_index)
    raise ValueError(f"Unsupported file extension '{ext}' for file '{filename}'. Supported: .xlsx, .xlsm, .csv, .tsv, .xml")
