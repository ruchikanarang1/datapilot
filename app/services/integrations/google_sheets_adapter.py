from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.schemas.google_drive import DriveFileDetail, DriveTabInfo
from app.services.ingestion.excel_parser import ParsedSheet, _parse_grid
from app.services.integrations.google_drive_client import (
    GoogleDriveApiClient,
    GoogleDriveApiError,
    google_drive_client,
)


@dataclass
class GoogleSheetsFetchResult:
    detail: DriveFileDetail
    selected_tabs: list[DriveTabInfo]
    sheets: list[ParsedSheet]
    snapshot_hash: str
    tab_hashes: dict[str, str]
    total_cells: int


def _normalize_cell(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip() if value.strip() != "" else None
    return value


def _compute_tab_hash(tab_id: int, title: str, headers: list[str], rows: list[list[Any]]) -> str:
    payload = json.dumps(
        {"tab_id": tab_id, "title": title, "headers": headers, "rows": rows},
        default=str,
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def fetch_spreadsheet_as_parsed_sheets(
    access_token: str,
    spreadsheet_id: str,
    *,
    selected_tab_ids: list[int] | None = None,
    client: GoogleDriveApiClient | None = None,
    file_index: int = 0,
) -> GoogleSheetsFetchResult:
    """Convert a Google Spreadsheet's selected tabs into ParsedSheets via the shared _parse_grid logic."""
    api_client = client or google_drive_client
    detail = await api_client.get_spreadsheet_metadata(access_token, spreadsheet_id)

    if selected_tab_ids:
        wanted = set(selected_tab_ids)
        tabs = [t for t in detail.tabs if t.sheet_id in wanted]
    else:
        tabs = list(detail.tabs)

    if not tabs:
        raise GoogleDriveApiError(
            f"No matching tabs found in spreadsheet '{detail.name}'.",
            status_code=400,
        )

    parsed_sheets: list[ParsedSheet] = []
    tab_hashes: dict[str, str] = {}
    total_cells = 0

    for tab in tabs:
        raw_grid = await api_client.read_tab_values(
            access_token,
            spreadsheet_id,
            tab.title,
            row_count_hint=tab.row_count,
            col_count_hint=tab.column_count,
        )
        if not raw_grid:
            continue

        width = max(len(r) for r in raw_grid)
        if width == 0:
            continue

        total_cells += len(raw_grid) * width
        if total_cells > settings.GOOGLE_SHEETS_MAX_CELLS:
            raise GoogleDriveApiError(
                f"Spreadsheet '{detail.name}' exceeds the maximum cell limit ({settings.GOOGLE_SHEETS_MAX_CELLS:,} cells).",
                status_code=413,
            )

        rectangular_grid: list[list[Any]] = [
            [_normalize_cell(r[c]) if c < len(r) else None for c in range(width)]
            for r in raw_grid
        ]
        safe_tab = re.sub(r"[^a-zA-Z0-9]+", "_", tab.title).strip("_").lower() or f"tab_{tab.sheet_id}"
        sheet_id = f"f{file_index}_gs_{tab.sheet_id}_{safe_tab}"

        parsed = _parse_grid(
            rectangular_grid,
            sheet_id=sheet_id,
            source_file=f"gsheet://{spreadsheet_id}/{detail.name}",
            sheet_name=tab.title,
        )
        if parsed is None:
            continue

        parsed_sheets.append(parsed)
        tab_hashes[str(tab.sheet_id)] = _compute_tab_hash(
            tab.sheet_id,
            tab.title,
            parsed.headers,
            parsed.rows,
        )

    if not parsed_sheets:
        raise GoogleDriveApiError(
            f"All selected tabs in '{detail.name}' are empty or contain no tabular data.",
            status_code=400,
        )

    snapshot_payload = json.dumps(tab_hashes, sort_keys=True)
    snapshot_hash = hashlib.sha256(snapshot_payload.encode("utf-8")).hexdigest()

    return GoogleSheetsFetchResult(
        detail=detail,
        selected_tabs=tabs,
        sheets=parsed_sheets,
        snapshot_hash=snapshot_hash,
        tab_hashes=tab_hashes,
        total_cells=total_cells,
    )
