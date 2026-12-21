from __future__ import annotations

import asyncio
import random
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import structlog
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings
from app.db.engine import analytics_engine, app_engine
from app.schemas.google_drive import GoogleSyncStatus
from app.schemas.ingestion import ETLJobStatus
from app.services.dashboard.service import refresh_dashboards_for_schema
from app.services.ingestion.pipeline import job_store, run_ingestion_pipeline
from app.services.ingestion.postgres_loader import load_prepared_tables
from app.services.integrations.google_drive_client import (
    GoogleDriveApiClient,
    GoogleDriveApiError,
    google_drive_client,
)
from app.services.integrations.google_drive_store import google_drive_store
from app.services.integrations.google_sheets_adapter import fetch_spreadsheet_as_parsed_sheets

logger = structlog.get_logger(__name__)

_MAX_RETRIES = 5
_SAFE_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _validate_ident(name: str) -> str:
    if not _SAFE_IDENT_RE.match(name):
        raise ValueError(f"Unsafe SQL identifier: '{name}'")
    return name


async def get_valid_access_token(
    account_id: str,
    *,
    client: GoogleDriveApiClient | None = None,
    app_db: AsyncEngine | None = None,
) -> str:
    """Return a valid Google OAuth access token, refreshing automatically if near expiry."""
    api = client or google_drive_client
    rec = await google_drive_store.get_account_record(account_id, engine=app_db)
    if rec is None or rec["status"] == "disconnected":
        raise GoogleDriveApiError("Google Drive account is disconnected.", status_code=401)

    now = datetime.now(timezone.utc)
    if rec["access_token"] and rec["token_expires_at"] > (now + timedelta(seconds=120)):
        return rec["access_token"]

    refreshed = await api.refresh_access_token(rec["refresh_token"])
    await google_drive_store.update_account_tokens(
        account_id,
        access_token=refreshed["access_token"],
        expires_in=refreshed["expires_in"],
        engine=app_db,
    )
    return refreshed["access_token"]


async def setup_watch_channel_for_account(
    account_id: str,
    *,
    client: GoogleDriveApiClient | None = None,
    app_db: AsyncEngine | None = None,
) -> dict | None:
    """Register a Drive Changes webhook channel if GOOGLE_DRIVE_WEBHOOK_URL is configured."""
    webhook_url = settings.GOOGLE_DRIVE_WEBHOOK_URL
    if not webhook_url:
        return None
    api = client or google_drive_client
    access_token = await get_valid_access_token(account_id, client=api, app_db=app_db)
    rec = await google_drive_store.get_account_record(account_id, engine=app_db)
    page_token = (rec or {}).get("changes_page_token")
    if not page_token:
        page_token = await api.get_changes_start_token(access_token)
        await google_drive_store.update_changes_page_token(account_id, page_token, engine=app_db)

    # Stop any existing active watch channels for this account before registering a new one
    old_channels = await google_drive_store.list_active_watch_channels_for_account(account_id, engine=app_db)
    for ch in old_channels:
        await api.stop_watch_channel(access_token, channel_id=ch["channel_id"], resource_id=ch["resource_id"])
        await google_drive_store.deactivate_watch_channel(ch["channel_id"], engine=app_db)

    channel_id = f"dp_ch_{uuid4().hex[:16]}"
    webhook_token = settings.GOOGLE_DRIVE_WEBHOOK_SECRET or uuid4().hex
    res = await api.watch_changes(
        access_token,
        page_token=page_token,
        channel_id=channel_id,
        address=webhook_url,
        webhook_token=webhook_token,
    )
    resource_id = str(res.get("resourceId", ""))
    exp_ms = int(res.get("expiration", int((datetime.now(timezone.utc) + timedelta(days=6)).timestamp() * 1000)))
    await google_drive_store.save_watch_channel(
        channel_id=channel_id,
        account_id=account_id,
        resource_id=resource_id,
        webhook_token=webhook_token,
        expiration_ms=exp_ms,
        engine=app_db,
    )
    return {"channel_id": channel_id, "resource_id": resource_id, "expiration_ms": exp_ms}


async def process_drive_changes_for_account(
    account_id: str,
    *,
    client: GoogleDriveApiClient | None = None,
    app_db: AsyncEngine | None = None,
) -> int:
    """Fetch Drive Changes API feed from saved page_token, record journal entries, and advance cursor."""
    api = client or google_drive_client
    rec = await google_drive_store.get_account_record(account_id, engine=app_db)
    if rec is None or rec["status"] == "disconnected":
        return 0
    access_token = await get_valid_access_token(account_id, client=api, app_db=app_db)
    page_token = rec.get("changes_page_token")
    if not page_token:
        start_tok = await api.get_changes_start_token(access_token)
        await google_drive_store.update_changes_page_token(account_id, start_tok, engine=app_db)
        return 0

    total_recorded = 0
    while page_token:
        feed = await api.list_changes(access_token, page_token)
        changes = feed.get("changes", [])
        next_tok = feed.get("nextPageToken")
        new_start_tok = feed.get("newStartPageToken")
        cursor_to_save = next_tok or new_start_tok
        total_recorded += await google_drive_store.record_drive_changes(
            account_id=account_id,
            changes=changes,
            new_page_token=cursor_to_save,
            engine=app_db,
        )
        page_token = next_tok
    return total_recorded


async def _promote_staging_to_target(
    db_engine: AsyncEngine,
    staging_schema: str,
    target_schema: str,
    prepared_items: list,
) -> None:
    """Promote validated staging dataset into target_schema, preserving PKs/FKs/indexes."""
    _validate_ident(staging_schema)
    _validate_ident(target_schema)
    dialect = db_engine.dialect.name

    async with db_engine.begin() as conn:
        if dialect == "postgresql":
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {target_schema}"))
            existing_tables = await conn.run_sync(
                lambda sc: inspect(sc).get_table_names(schema=target_schema)
            )
            for old_tbl in existing_tables:
                _validate_ident(old_tbl)
                await conn.execute(text(f"DROP TABLE IF EXISTS {target_schema}.{old_tbl} CASCADE"))
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {staging_schema} CASCADE"))
        else:
            existing_tbls = await conn.run_sync(lambda sc: inspect(sc).get_table_names())
            for old_t in existing_tbls:
                _validate_ident(old_t)
                await conn.execute(text(f"DROP TABLE IF EXISTS {old_t}"))

    await load_prepared_tables(target_schema, prepared_items, engine=db_engine)


async def _cleanup_staging_schema(
    db_engine: AsyncEngine,
    staging_schema: str,
) -> None:
    if db_engine.dialect.name != "postgresql":
        return
    try:
        _validate_ident(staging_schema)
        async with db_engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {staging_schema} CASCADE"))
    except Exception:
        pass


async def reconcile_all_accounts(
    *,
    client: GoogleDriveApiClient | None = None,
    app_db: AsyncEngine | None = None,
) -> int:
    """Poll Drive Changes API for all active accounts to recover any missed webhooks."""
    account_ids = await google_drive_store.list_active_account_ids(engine=app_db)
    total = 0
    for aid in account_ids:
        try:
            total += await process_drive_changes_for_account(aid, client=client, app_db=app_db)
        except Exception as exc:
            logger.warning("periodic_drive_reconcile_failed", account_id=aid, error=str(exc))
    return total


class GoogleDriveSyncWorker:
    """Coalescing batch sync worker with atomic DB claiming, backoff, and restart recovery."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def sync_connection(
        self,
        connection_id: str,
        *,
        use_llm: bool = True,
        force: bool = False,
        already_claimed: bool = False,
        client: GoogleDriveApiClient | None = None,
        app_db: AsyncEngine | None = None,
        analytics_db: AsyncEngine | None = None,
    ) -> dict:
        """Fetch latest sheet snapshot, run shared pipeline in staging, and promote atomically."""
        if already_claimed:
            conn_obj = await google_drive_store.get_sheet_connection(connection_id, engine=app_db)
        else:
            conn_obj = await google_drive_store.try_claim_connection(connection_id, engine=app_db)
            if conn_obj is None:
                existing = await google_drive_store.get_sheet_connection(connection_id, engine=app_db)
                if existing is None:
                    raise KeyError(f"Unknown Google Sheet connection: {connection_id}")
                return {"connection_id": connection_id, "status": "already_syncing"}

        if conn_obj is None:
            raise KeyError(f"Unknown Google Sheet connection: {connection_id}")

        sync_started_iso = datetime.now(timezone.utc).isoformat()
        consumed_pending = conn_obj.pending_changes_count
        is_initial = conn_obj.initial_job_id is None
        db_target = analytics_db or analytics_engine
        staging_schema = f"stg_{uuid4().hex[:10]}"

        try:
            access_token = await get_valid_access_token(conn_obj.account_id, client=client, app_db=app_db)
            fetch_res = await fetch_spreadsheet_as_parsed_sheets(
                access_token,
                conn_obj.spreadsheet_id,
                selected_tab_ids=conn_obj.selected_tab_ids or None,
                client=client,
            )

            if not force and not is_initial and conn_obj.last_snapshot_hash == fetch_res.snapshot_hash:
                await google_drive_store.update_sync_outcome(
                    connection_id,
                    status=GoogleSyncStatus.SYNCED,
                    consumed_pending=consumed_pending,
                    spreadsheet_name=fetch_res.detail.name,
                    selected_tab_ids=[t.sheet_id for t in fetch_res.selected_tabs],
                    selected_tab_names=[t.title for t in fetch_res.selected_tabs],
                    observed_version=fetch_res.detail.modified_time,
                    retry_count=0,
                    error=None,
                    engine=app_db,
                )
                await google_drive_store.mark_journal_entries_processed(
                    conn_obj.account_id,
                    conn_obj.spreadsheet_id,
                    up_to_iso=sync_started_iso,
                    engine=app_db,
                )
                return {"connection_id": connection_id, "status": "synced", "unchanged": True}

            report = job_store.create(conn_obj.dataset_slug)
            sqlite_staging_engine: AsyncEngine | None = None
            if not is_initial and db_target.dialect.name != "postgresql":
                sqlite_staging_engine = create_async_engine("sqlite+aiosqlite:///:memory:")

            await job_store.persist(report, engine=app_db)
            try:
                result = await run_ingestion_pipeline(
                    report.job_id,
                    [],
                    use_llm=use_llm,
                    target_engine=sqlite_staging_engine or db_target,
                    pre_parsed_sheets=fetch_res.sheets,
                    fixed_target_schema=conn_obj.target_schema if is_initial else (
                        staging_schema if db_target.dialect.name == "postgresql" else conn_obj.target_schema
                    ),
                )
            finally:
                if sqlite_staging_engine is not None:
                    await sqlite_staging_engine.dispose()

            if result.status != ETLJobStatus.COMPLETED:
                raise RuntimeError(result.error or result.pause_reason or f"Ingestion ended with status {result.status.value}")

            if not is_initial:
                prepared_items = job_store.get_prepared(result.job_id) or []
                await _promote_staging_to_target(
                    db_target,
                    staging_schema,
                    conn_obj.target_schema,
                    prepared_items,
                )
                result.target_schema = conn_obj.target_schema
                await job_store.persist(result, engine=app_db)

            await google_drive_store.update_sync_outcome(
                connection_id,
                status=GoogleSyncStatus.SYNCED,
                initial_job_id=result.job_id,
                snapshot_hash=fetch_res.snapshot_hash,
                spreadsheet_name=fetch_res.detail.name,
                selected_tab_ids=[t.sheet_id for t in fetch_res.selected_tabs],
                selected_tab_names=[t.title for t in fetch_res.selected_tabs],
                observed_version=fetch_res.detail.modified_time,
                retry_count=0,
                error=None,
                consumed_pending=consumed_pending,
                bump_schema_version=not is_initial,
                engine=app_db,
            )

            await google_drive_store.mark_journal_entries_processed(
                conn_obj.account_id,
                conn_obj.spreadsheet_id,
                up_to_iso=sync_started_iso,
                engine=app_db,
            )

            # Refresh dependent dashboards only AFTER successful reconciliation
            if not is_initial:
                await refresh_dashboards_for_schema(conn_obj.target_schema, engine_override=db_target)

            return {
                "connection_id": connection_id,
                "status": "synced",
                "job_id": result.job_id,
                "target_schema": conn_obj.target_schema,
                "rows_loaded": result.total_rows_loaded,
            }
        except Exception as exc:
            if not is_initial:
                await _cleanup_staging_schema(db_target, staging_schema)
            next_retry = conn_obj.retry_count + 1
            dead = next_retry >= _MAX_RETRIES
            backoff_secs = min(300.0, (2.0**next_retry) + random.uniform(0.1, 1.0))
            await google_drive_store.update_sync_outcome(
                connection_id,
                status=GoogleSyncStatus.DEAD_LETTER if dead else GoogleSyncStatus.DIRTY,
                retry_count=next_retry,
                next_retry_at=None if dead else (datetime.now(timezone.utc) + timedelta(seconds=backoff_secs)),
                error=str(exc),
                consumed_pending=0,
                engine=app_db,
            )
            logger.warning(
                "google_sheet_sync_failed",
                connection_id=connection_id,
                retry_count=next_retry,
                dead_letter=dead,
                error=str(exc),
            )
            return {"connection_id": connection_id, "status": "dead_letter" if dead else "retry_scheduled", "error": str(exc)}

    async def run_batch_once(
        self,
        *,
        use_llm: bool = True,
        client: GoogleDriveApiClient | None = None,
        app_db: AsyncEngine | None = None,
        analytics_db: AsyncEngine | None = None,
    ) -> int:
        due = await google_drive_store.claim_due_dirty_connections(
            debounce_seconds=settings.GOOGLE_SHEETS_SYNC_DEBOUNCE_SECONDS,
            limit=settings.GOOGLE_SHEETS_SYNC_BATCH_SIZE,
            engine=app_db,
        )
        if not due:
            return 0
        sem = asyncio.Semaphore(settings.GOOGLE_SHEETS_SYNC_MAX_CONCURRENCY)

        async def _run_one(cid: str) -> None:
            async with sem:
                await self.sync_connection(
                    cid,
                    use_llm=use_llm,
                    already_claimed=True,
                    client=client,
                    app_db=app_db,
                    analytics_db=analytics_db,
                )

        await asyncio.gather(*(_run_one(c.connection_id) for c in due))
        return len(due)

    async def _loop(self) -> None:
        tick = 0
        while not self._stop_event.is_set():
            try:
                await self.run_batch_once(use_llm=True)
                if tick % 60 == 0:
                    await reconcile_all_accounts()
                    expiring = await google_drive_store.list_expiring_watch_channels(within_seconds=86400)
                    for ch in expiring:
                        try:
                            await setup_watch_channel_for_account(ch["account_id"])
                        except Exception as exc:
                            logger.warning("watch_channel_renewal_failed", account_id=ch["account_id"], error=str(exc))
                tick += 1
            except Exception as exc:
                logger.warning("google_drive_worker_tick_error", error=str(exc))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


google_drive_sync_worker = GoogleDriveSyncWorker()
