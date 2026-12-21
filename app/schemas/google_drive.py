from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class GoogleSyncStatus(str, Enum):
    PENDING_INITIAL = "pending_initial"
    SYNCED = "synced"
    DIRTY = "dirty"
    SYNCING = "syncing"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"
    DISCONNECTED = "disconnected"


class GoogleAccountConnectionPublic(BaseModel):
    """Public view of a Google Drive OAuth connection (never exposes tokens)."""

    account_id: str
    user_id: str
    workspace: str
    google_email: str
    google_sub: str
    scopes: list[str] = Field(default_factory=list)
    status: str = "active"
    created_at: datetime
    updated_at: datetime


class DriveTabInfo(BaseModel):
    sheet_id: int
    title: str
    index: int = 0
    row_count: int = 0
    column_count: int = 0


class DriveFileSummary(BaseModel):
    file_id: str
    name: str
    mime_type: str
    is_google_sheet: bool
    modified_time: str | None = None
    owners: list[str] = Field(default_factory=list)
    trashed: bool = False
    web_view_link: str | None = None


class DriveFileListResponse(BaseModel):
    files: list[DriveFileSummary] = Field(default_factory=list)
    next_page_token: str | None = None


class DriveFileDetail(DriveFileSummary):
    tabs: list[DriveTabInfo] = Field(default_factory=list)


class SpreadsheetSelection(BaseModel):
    spreadsheet_id: str = Field(min_length=1, max_length=256)
    tab_ids: list[int] | None = None
    dataset_slug: str | None = Field(default=None, max_length=80)


class GoogleSheetConnectRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=120)
    spreadsheets: list[SpreadsheetSelection] = Field(min_length=1, max_length=25)
    use_llm: bool = True


class GoogleSheetUpdateRequest(BaseModel):
    selected_tab_ids: list[int] | None = None
    sync_enabled: bool | None = None


class GoogleSheetConnectionPublic(BaseModel):
    connection_id: str
    account_id: str
    user_id: str
    workspace: str
    spreadsheet_id: str
    spreadsheet_name: str
    selected_tab_ids: list[int] = Field(default_factory=list)
    selected_tab_names: list[str] = Field(default_factory=list)
    dataset_slug: str
    target_schema: str
    initial_job_id: str | None = None
    last_successful_sync_at: datetime | None = None
    last_observed_version: str | None = None
    last_snapshot_hash: str | None = None
    sync_status: GoogleSyncStatus = GoogleSyncStatus.PENDING_INITIAL
    pending_changes_count: int = 0
    retry_count: int = 0
    last_error: str | None = None
    sync_enabled: bool = True
    schema_version: int = 1
    created_at: datetime
    updated_at: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)
