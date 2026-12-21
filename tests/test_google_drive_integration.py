from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.schemas.dashboard import ChartType, DashboardSpec, KPICardSpec, NumberFormat, ThemeConfig
from app.schemas.google_drive import (
    DriveFileDetail,
    DriveTabInfo,
    GoogleSyncStatus,
)
from app.services.dashboard.service import dashboard_store
from app.services.integrations.google_drive_client import (
    GoogleDriveApiError,
    create_oauth_state,
    decrypt_token,
    encrypt_token,
    verify_oauth_state,
)
from app.services.integrations.google_drive_store import GoogleDriveStore, google_drive_store
from app.services.integrations.google_drive_sync import (
    GoogleDriveSyncWorker,
    get_valid_access_token,
    process_drive_changes_for_account,
    reconcile_all_accounts,
    setup_watch_channel_for_account,
)
from app.services.integrations.google_sheets_adapter import fetch_spreadsheet_as_parsed_sheets


class _MockDriveClient:
    """Deterministic mock of GoogleDriveApiClient for unit & integration tests."""

    def __init__(self) -> None:
        self.refresh_calls = 0
        self.stopped_channels: list[str] = []
        self.fail_next_read = False
        self.version = "1"
        self.tabs = [
            DriveTabInfo(sheet_id=101, title="Orders", index=0, row_count=10, column_count=5),
            DriveTabInfo(sheet_id=102, title="EmptyTab", index=1, row_count=5, column_count=3),
        ]
        self.tab_values: dict[str, list[list[Any]]] = {
            "Orders": [
                ["Order ID", "Customer", "Order Date", "Amount", "Paid"],
                ["ORD-1", "Apex Traders", "2026-01-10", 1500.5, True],
                ["ORD-2", "Beacon Co", "2026-01-11", 2500, False],
                ["", None, None, None],  # uneven / blank row
            ],
            "EmptyTab": [],
        }
        self.changes_feed: list[dict[str, Any]] = []
        self.next_page_token: str | None = None
        self.new_start_page_token = "tok_2"

    async def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        self.refresh_calls += 1
        return {"access_token": f"refreshed_tok_{self.refresh_calls}", "expires_in": 3600}

    async def get_spreadsheet_metadata(self, access_token: str, spreadsheet_id: str) -> DriveFileDetail:
        return DriveFileDetail(
            file_id=spreadsheet_id,
            name="Q1 Sales Sheet",
            mime_type="application/vnd.google-apps.spreadsheet",
            is_google_sheet=True,
            modified_time=f"2026-01-12T10:00:0{self.version}Z",
            owners=["owner@example.com"],
            trashed=False,
            tabs=self.tabs,
        )

    async def read_tab_values(
        self,
        access_token: str,
        spreadsheet_id: str,
        tab_title: str,
        *,
        row_count_hint: int = 0,
        col_count_hint: int = 0,
        chunk_rows: int = 5000,
    ) -> list[list[Any]]:
        if self.fail_next_read:
            raise GoogleDriveApiError("Simulated Drive 503", status_code=503, retryable=True)
        return self.tab_values.get(tab_title, [])

    async def get_changes_start_token(self, access_token: str) -> str:
        return "tok_1"

    async def list_changes(self, access_token: str, page_token: str) -> dict[str, Any]:
        return {
            "changes": self.changes_feed,
            "nextPageToken": self.next_page_token,
            "newStartPageToken": self.new_start_page_token,
        }

    async def watch_changes(self, access_token: str, **kwargs) -> dict[str, Any]:
        return {"resourceId": "res_new", "expiration": "9999999999999"}

    async def stop_watch_channel(self, access_token: str, *, channel_id: str, resource_id: str) -> None:
        self.stopped_channels.append(channel_id)


def test_oauth_token_encryption_and_csrf_state():
    secret = "ya29.super-secret-refresh-token"
    enc = encrypt_token(secret)
    assert enc != secret
    assert decrypt_token(enc) == secret

    state = create_oauth_state(user_id="usr_1", workspace="ws_alpha")
    claims = verify_oauth_state(state)
    assert claims["sub"] == "usr_1"
    assert claims["workspace"] == "ws_alpha"

    with pytest.raises(GoogleDriveApiError):
        verify_oauth_state(state + "tampered")


@pytest.mark.asyncio
async def test_token_refresh_ownership_and_disconnect(tmp_path):
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    store = GoogleDriveStore()
    mock_client = _MockDriveClient()

    # Temporarily point global store helper via direct store methods + monkeypatch
    from app.services.integrations import google_drive_sync as sync_mod
    orig_store = sync_mod.google_drive_store
    sync_mod.google_drive_store = store
    try:
        acc = await store.upsert_account(
            user_id="usr_owner",
            workspace="ws_1",
            google_email="owner@example.com",
            google_sub="sub_123",
            scopes=["drive.readonly"],
            access_token="expired_tok",
            refresh_token="refresh_tok_1",
            expires_in=-120,  # already expired
            changes_page_token="tok_1",
            engine=app_db,
        )
        # Ownership check
        assert await store.get_account_record(acc.account_id, user_id="other_usr", workspace="ws_1", engine=app_db) is None
        assert await store.get_account_record(acc.account_id, user_id="usr_owner", workspace="ws_2", engine=app_db) is None

        # Auto refresh
        valid_tok = await get_valid_access_token(acc.account_id, client=mock_client, app_db=app_db)
        assert valid_tok == "refreshed_tok_1"
        assert mock_client.refresh_calls == 1

        # Disconnect clears tokens
        assert await store.disconnect_account(acc.account_id, user_id="usr_owner", workspace="ws_1", engine=app_db) is True
        with pytest.raises(GoogleDriveApiError):
            await get_valid_access_token(acc.account_id, client=mock_client, app_db=app_db)
    finally:
        sync_mod.google_drive_store = orig_store
        await app_db.dispose()


@pytest.mark.asyncio
async def test_sheets_adapter_handles_types_empty_tabs_and_cell_limit():
    mock_client = _MockDriveClient()
    res = await fetch_spreadsheet_as_parsed_sheets("tok", "sheet_abc", client=mock_client)
    assert len(res.sheets) == 1  # EmptyTab skipped cleanly
    s = res.sheets[0]
    assert s.sheet_name == "Orders"
    assert s.headers == ["Order ID", "Customer", "Order Date", "Amount", "Paid"]
    assert s.rows[0][3] == 1500.5  # numeric preserved
    assert s.rows[0][4] is True    # boolean preserved

    # Enforce max cells limit
    orig_max = settings.GOOGLE_SHEETS_MAX_CELLS
    settings.GOOGLE_SHEETS_MAX_CELLS = 5
    try:
        with pytest.raises(GoogleDriveApiError, match="maximum cell limit"):
            await fetch_spreadsheet_as_parsed_sheets("tok", "sheet_abc", client=mock_client)
    finally:
        settings.GOOGLE_SHEETS_MAX_CELLS = orig_max


@pytest.mark.asyncio
async def test_change_journal_coalescing_restart_recovery_and_reconciliation(tmp_path):
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    analytics_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'analytics.db'}")
    mock_client = _MockDriveClient()

    from app.services.integrations import google_drive_sync as sync_mod
    orig_store = sync_mod.google_drive_store
    sync_mod.google_drive_store = google_drive_store
    try:
        acc = await google_drive_store.upsert_account(
            user_id="usr_1",
            workspace="ws_1",
            google_email="u@example.com",
            google_sub="sub_1",
            scopes=["drive.readonly"],
            access_token="valid_tok",
            refresh_token="ref_tok",
            expires_in=3600,
            changes_page_token="tok_1",
            engine=app_db,
        )
        await google_drive_store.save_watch_channel(
            channel_id="ch_1",
            account_id=acc.account_id,
            resource_id="res_1",
            webhook_token="secret_tok",
            expiration_ms=int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp() * 1000),
            engine=app_db,
        )
        # Webhook validation
        assert await google_drive_store.validate_webhook_channel(
            channel_id="ch_1", resource_id="res_1", webhook_token="bad", engine=app_db
        ) is None
        assert await google_drive_store.validate_webhook_channel(
            channel_id="ch_1", resource_id="res_1", webhook_token="secret_tok", engine=app_db
        ) == acc.account_id

        # Expiring watch channel detection
        expiring = await google_drive_store.list_expiring_watch_channels(within_seconds=86400, engine=app_db)
        assert len(expiring) >= 1

        conn_obj = await google_drive_store.create_or_get_sheet_connection(
            account_id=acc.account_id,
            user_id="usr_1",
            workspace="ws_1",
            spreadsheet_id="sheet_xyz",
            spreadsheet_name="Q1 Sales Sheet",
            selected_tab_ids=[101, 102],
            selected_tab_names=["Orders", "EmptyTab"],
            dataset_slug="q1_sales",
            target_schema="ds_q1_sales_test",
            engine=app_db,
        )

        # 1. Initial sync runs shared ingestion pipeline
        worker = GoogleDriveSyncWorker()
        res1 = await worker.sync_connection(
            conn_obj.connection_id,
            use_llm=False,
            force=True,
            client=mock_client,
            app_db=app_db,
            analytics_db=analytics_db,
        )
        assert res1["status"] == "synced"
        assert res1["rows_loaded"] == 2

        # Register a dashboard on that target_schema to verify refresh after sync
        dash = DashboardSpec(
            dashboard_id="dash_gs_test",
            title="Q1 Sales",
            description="Test",
            executive_summary="Test",
            mode="auto",
            target_schema="ds_q1_sales_test",
            theme=ThemeConfig(),
            kpis=[
                KPICardSpec(
                    kpi_id="k1",
                    title="Orders Count",
                    sql_query="SELECT COUNT(*) AS cnt FROM tbl_orders",
                    value_column="cnt",
                    number_format=NumberFormat.INTEGER,
                    value=2,
                    formatted_value="2",
                )
            ],
            charts=[],
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        dashboard_store.save(dash)

        # 2. Simulate 3 edits arriving via Drive Changes API -> coalesced into 1 dirty connection
        for ver in ("2", "3", "4"):
            mock_client.changes_feed = [
                {"fileId": "sheet_xyz", "removed": False, "file": {"id": "sheet_xyz", "version": ver, "trashed": False}}
            ]
            await process_drive_changes_for_account(acc.account_id, client=mock_client, app_db=app_db)

        # Duplicate delivery of version 4 is idempotent in journal
        await process_drive_changes_for_account(acc.account_id, client=mock_client, app_db=app_db)

        dirty_conn = await google_drive_store.get_sheet_connection(conn_obj.connection_id, engine=app_db)
        assert dirty_conn is not None
        assert dirty_conn.sync_status == GoogleSyncStatus.DIRTY
        assert dirty_conn.pending_changes_count == 3

        # 3. Failed sync preserves last valid dataset and schedules retry
        mock_client.fail_next_read = True
        fail_res = await worker.sync_connection(
            conn_obj.connection_id, use_llm=False, client=mock_client, app_db=app_db, analytics_db=analytics_db
        )
        assert fail_res["status"] == "retry_scheduled"
        async with analytics_db.connect() as c:
            cnt_before = (await c.execute(text("SELECT COUNT(*) FROM tbl_orders"))).scalar()
        assert cnt_before == 2  # Intact!

        # 4. Update sheet rows (add 1 row, update 1 row, delete 1 row) + rename tab and run reconciliation
        mock_client.fail_next_read = False
        mock_client.tabs[0] = DriveTabInfo(sheet_id=101, title="Orders_Renamed", index=0, row_count=10, column_count=5)
        mock_client.tab_values["Orders_Renamed"] = [
            ["Order ID", "Customer", "Order Date", "Amount", "Paid"],
            ["ORD-1", "Apex Traders Updated", "2026-01-10", 1750.0, True],  # updated
            ["ORD-3", "Nova Corp", "2026-01-12", 900, True],               # inserted (ORD-2 deleted)
        ]
        await google_drive_store.mark_connection_dirty(conn_obj.connection_id, engine=app_db)
        orig_deb = settings.GOOGLE_SHEETS_SYNC_DEBOUNCE_SECONDS
        settings.GOOGLE_SHEETS_SYNC_DEBOUNCE_SECONDS = 0.0
        try:
            # Atomic DB claiming: run_batch_once claims & syncs, second concurrent claim returns 0
            ran = await worker.run_batch_once(
                use_llm=False, client=mock_client, app_db=app_db, analytics_db=analytics_db
            )
            assert ran == 1
            ran_again = await worker.run_batch_once(
                use_llm=False, client=mock_client, app_db=app_db, analytics_db=analytics_db
            )
            assert ran_again == 0
        finally:
            settings.GOOGLE_SHEETS_SYNC_DEBOUNCE_SECONDS = orig_deb

        after_sync = await google_drive_store.get_sheet_connection(conn_obj.connection_id, engine=app_db)
        assert after_sync is not None
        assert after_sync.sync_status == GoogleSyncStatus.SYNCED
        assert after_sync.initial_job_id != res1["job_id"]  # updated to latest job
        assert after_sync.selected_tab_names == ["Orders_Renamed", "EmptyTab"]

        # Journal entries marked processed ONLY after successful reconciliation
        async with app_db.connect() as c:
            unproc = (
                await c.execute(
                    text("SELECT COUNT(*) FROM datapilot_google_change_journal WHERE processed = 0")
                )
            ).scalar()
            assert unproc == 0

        # Verify row delete/update/insert reflected in analytics_db
        async with analytics_db.connect() as c:
            rows_after = (await c.execute(text("SELECT order_id, customer FROM tbl_orders_renamed ORDER BY order_id"))).fetchall()
            assert len(rows_after) == 2
            assert rows_after[0][0] == "ORD-1" and "UPDATED" in str(rows_after[0][1]).upper()
            assert rows_after[1][0] == "ORD-3"

        # 5. Column removal triggers actionable warning on saved dashboard
        mock_client.tab_values["Orders_Renamed"] = [
            ["Customer", "Amount"],
            ["Apex Traders", 1750.0],
        ]
        await google_drive_store.mark_connection_dirty(conn_obj.connection_id, engine=app_db)
        await worker.sync_connection(
            conn_obj.connection_id, use_llm=False, client=mock_client, app_db=app_db, analytics_db=analytics_db
        )
        warned_dash = dashboard_store.get("dash_gs_test")
        assert warned_dash is not None
        assert any("renamed or removed" in w for w in warned_dash.warnings)

        # 6. Periodic reconciliation recovers missed changes + watch renewal stops old channel
        mock_client.changes_feed = [
            {"fileId": "sheet_xyz", "removed": False, "file": {"id": "sheet_xyz", "version": "99", "trashed": False}}
        ]
        rec_cnt = await reconcile_all_accounts(client=mock_client, app_db=app_db)
        assert rec_cnt == 1

        from app.core.config import settings as cfg
        orig_wh = cfg.GOOGLE_DRIVE_WEBHOOK_URL
        cfg.GOOGLE_DRIVE_WEBHOOK_URL = "https://example.com/api/integrations/google/drive/webhook"
        try:
            await setup_watch_channel_for_account(acc.account_id, client=mock_client, app_db=app_db)
            assert "ch_1" in mock_client.stopped_channels
        finally:
            cfg.GOOGLE_DRIVE_WEBHOOK_URL = orig_wh

        # 7. Simulate server crash while SYNCING -> recover_stuck_syncing restores DIRTY
        await google_drive_store.update_sync_outcome(conn_obj.connection_id, status=GoogleSyncStatus.SYNCING, engine=app_db)
        recovered = await google_drive_store.recover_stuck_syncing(engine=app_db)
        assert recovered == 1
        after_rec = await google_drive_store.get_sheet_connection(conn_obj.connection_id, engine=app_db)
        assert after_rec is not None and after_rec.sync_status == GoogleSyncStatus.DIRTY
    finally:
        sync_mod.google_drive_store = orig_store
        dashboard_store._dashboards.pop("dash_gs_test", None)
        await app_db.dispose()
        await analytics_db.dispose()
