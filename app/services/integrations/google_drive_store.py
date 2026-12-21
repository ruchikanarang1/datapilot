from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.engine import app_engine
from app.schemas.google_drive import (
    GoogleAccountConnectionPublic,
    GoogleSheetConnectionPublic,
    GoogleSyncStatus,
)
from app.services.integrations.google_drive_client import decrypt_token, encrypt_token


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def ensure_google_drive_tables(engine: AsyncEngine | None = None) -> None:
    target = engine or app_engine
    ddls = [
        """
        CREATE TABLE IF NOT EXISTS datapilot_google_accounts (
            account_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            workspace TEXT NOT NULL,
            google_email TEXT NOT NULL,
            google_sub TEXT NOT NULL,
            scopes_json TEXT NOT NULL,
            access_token_enc TEXT NOT NULL,
            refresh_token_enc TEXT NOT NULL,
            token_expires_at TEXT NOT NULL,
            changes_page_token TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS datapilot_google_sheet_connections (
            connection_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            workspace TEXT NOT NULL,
            spreadsheet_id TEXT NOT NULL,
            spreadsheet_name TEXT NOT NULL,
            selected_tab_ids_json TEXT NOT NULL,
            selected_tab_names_json TEXT NOT NULL,
            dataset_slug TEXT NOT NULL,
            target_schema TEXT NOT NULL,
            initial_job_id TEXT,
            last_successful_sync_at TEXT,
            last_observed_version TEXT,
            last_snapshot_hash TEXT,
            sync_status TEXT NOT NULL,
            pending_changes_count INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TEXT,
            dirty_since TEXT,
            last_error TEXT,
            sync_enabled INTEGER NOT NULL DEFAULT 1,
            schema_version INTEGER NOT NULL DEFAULT 1,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS datapilot_google_watch_channels (
            channel_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            webhook_token_hash TEXT NOT NULL,
            expiration_ms BIGINT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS datapilot_google_change_journal (
            event_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            spreadsheet_id TEXT NOT NULL,
            change_type TEXT NOT NULL,
            observed_version TEXT,
            removed INTEGER NOT NULL DEFAULT 0,
            processed INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL
        )
        """,
    ]
    async with target.begin() as conn:
        for ddl in ddls:
            await conn.execute(text(ddl))


class GoogleDriveStore:
    """Durable SQL store for Google OAuth accounts, Drive watch channels, change journal, and Sheets connections."""

    async def upsert_account(
        self,
        *,
        user_id: str,
        workspace: str,
        google_email: str,
        google_sub: str,
        scopes: list[str],
        access_token: str,
        refresh_token: str,
        expires_in: int,
        changes_page_token: str | None = None,
        engine: AsyncEngine | None = None,
    ) -> GoogleAccountConnectionPublic:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=max(60, expires_in))

        async with target.begin() as conn:
            existing = (
                await conn.execute(
                    text(
                        "SELECT account_id, refresh_token_enc, changes_page_token, created_at "
                        "FROM datapilot_google_accounts WHERE user_id = :uid AND workspace = :ws AND google_sub = :gsub"
                    ),
                    {"uid": user_id, "ws": workspace, "gsub": google_sub},
                )
            ).first()

            acc_enc = encrypt_token(access_token)
            ref_enc = encrypt_token(refresh_token) if refresh_token else (existing[1] if existing else "")
            if existing is None:
                account_id = f"gacc_{uuid4().hex[:12]}"
                created_at = now
                await conn.execute(
                    text(
                        """
                        INSERT INTO datapilot_google_accounts (
                            account_id, user_id, workspace, google_email, google_sub, scopes_json,
                            access_token_enc, refresh_token_enc, token_expires_at, changes_page_token,
                            status, created_at, updated_at
                        ) VALUES (
                            :account_id, :user_id, :workspace, :google_email, :google_sub, :scopes_json,
                            :access_token_enc, :refresh_token_enc, :token_expires_at, :changes_page_token,
                            'active', :created_at, :updated_at
                        )
                        """
                    ),
                    {
                        "account_id": account_id,
                        "user_id": user_id,
                        "workspace": workspace,
                        "google_email": google_email,
                        "google_sub": google_sub,
                        "scopes_json": json.dumps(scopes),
                        "access_token_enc": acc_enc,
                        "refresh_token_enc": ref_enc,
                        "token_expires_at": expires_at.isoformat(),
                        "changes_page_token": changes_page_token,
                        "created_at": created_at.isoformat(),
                        "updated_at": now.isoformat(),
                    },
                )
            else:
                account_id = existing[0]
                created_at = datetime.fromisoformat(existing[3])
                page_tok = changes_page_token or existing[2]
                await conn.execute(
                    text(
                        """
                        UPDATE datapilot_google_accounts
                        SET google_email = :google_email, scopes_json = :scopes_json,
                            access_token_enc = :access_token_enc, refresh_token_enc = :refresh_token_enc,
                            token_expires_at = :token_expires_at, changes_page_token = :changes_page_token,
                            status = 'active', updated_at = :updated_at
                        WHERE account_id = :account_id
                        """
                    ),
                    {
                        "account_id": account_id,
                        "google_email": google_email,
                        "scopes_json": json.dumps(scopes),
                        "access_token_enc": acc_enc,
                        "refresh_token_enc": ref_enc,
                        "token_expires_at": expires_at.isoformat(),
                        "changes_page_token": page_tok,
                        "updated_at": now.isoformat(),
                    },
                )

        return GoogleAccountConnectionPublic(
            account_id=account_id,
            user_id=user_id,
            workspace=workspace,
            google_email=google_email,
            google_sub=google_sub,
            scopes=scopes,
            status="active",
            created_at=created_at,
            updated_at=now,
        )

    async def list_accounts(
        self,
        *,
        user_id: str,
        workspace: str,
        engine: AsyncEngine | None = None,
    ) -> list[GoogleAccountConnectionPublic]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT account_id, user_id, workspace, google_email, google_sub, scopes_json, status, created_at, updated_at "
                        "FROM datapilot_google_accounts WHERE user_id = :uid AND workspace = :ws AND status != 'disconnected' "
                        "ORDER BY updated_at DESC"
                    ),
                    {"uid": user_id, "ws": workspace},
                )
            ).fetchall()
        return [
            GoogleAccountConnectionPublic(
                account_id=r[0],
                user_id=r[1],
                workspace=r[2],
                google_email=r[3],
                google_sub=r[4],
                scopes=json.loads(r[5]),
                status=r[6],
                created_at=datetime.fromisoformat(r[7]),
                updated_at=datetime.fromisoformat(r[8]),
            )
            for r in rows
        ]

    async def get_account_record(
        self,
        account_id: str,
        *,
        user_id: str | None = None,
        workspace: str | None = None,
        engine: AsyncEngine | None = None,
    ) -> dict[str, Any] | None:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        sql = (
            "SELECT account_id, user_id, workspace, google_email, google_sub, scopes_json, "
            "access_token_enc, refresh_token_enc, token_expires_at, changes_page_token, status "
            "FROM datapilot_google_accounts WHERE account_id = :aid"
        )
        params: dict[str, Any] = {"aid": account_id}
        if user_id is not None:
            sql += " AND user_id = :uid"
            params["uid"] = user_id
        if workspace is not None:
            sql += " AND workspace = :ws"
            params["ws"] = workspace
        async with target.connect() as conn:
            row = (await conn.execute(text(sql), params)).first()
        if row is None:
            return None
        return {
            "account_id": row[0],
            "user_id": row[1],
            "workspace": row[2],
            "google_email": row[3],
            "google_sub": row[4],
            "scopes": json.loads(row[5]),
            "access_token": decrypt_token(row[6]),
            "refresh_token": decrypt_token(row[7]),
            "token_expires_at": datetime.fromisoformat(row[8]),
            "changes_page_token": row[9],
            "status": row[10],
        }

    async def update_account_tokens(
        self,
        account_id: str,
        *,
        access_token: str,
        expires_in: int,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=max(60, expires_in))
        async with target.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE datapilot_google_accounts "
                    "SET access_token_enc = :acc, token_expires_at = :exp, updated_at = :ts "
                    "WHERE account_id = :aid"
                ),
                {
                    "aid": account_id,
                    "acc": encrypt_token(access_token),
                    "exp": expires_at.isoformat(),
                    "ts": now.isoformat(),
                },
            )

    async def update_changes_page_token(
        self,
        account_id: str,
        page_token: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            await conn.execute(
                text("UPDATE datapilot_google_accounts SET changes_page_token = :pt, updated_at = :ts WHERE account_id = :aid"),
                {"aid": account_id, "pt": page_token, "ts": now},
            )

    async def disconnect_account(
        self,
        account_id: str,
        *,
        user_id: str,
        workspace: str,
        engine: AsyncEngine | None = None,
    ) -> bool:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            res = await conn.execute(
                text(
                    "UPDATE datapilot_google_accounts "
                    "SET status = 'disconnected', access_token_enc = '', refresh_token_enc = '', updated_at = :ts "
                    "WHERE account_id = :aid AND user_id = :uid AND workspace = :ws"
                ),
                {"aid": account_id, "uid": user_id, "ws": workspace, "ts": now},
            )
            await conn.execute(
                text("UPDATE datapilot_google_watch_channels SET active = 0, updated_at = :ts WHERE account_id = :aid"),
                {"aid": account_id, "ts": now},
            )
            await conn.execute(
                text(
                    "UPDATE datapilot_google_sheet_connections "
                    "SET sync_enabled = 0, sync_status = :st, updated_at = :ts "
                    "WHERE account_id = :aid AND user_id = :uid AND workspace = :ws"
                ),
                {"aid": account_id, "uid": user_id, "ws": workspace, "st": GoogleSyncStatus.DISCONNECTED.value, "ts": now},
            )
            return res.rowcount > 0

    async def save_watch_channel(
        self,
        *,
        channel_id: str,
        account_id: str,
        resource_id: str,
        webhook_token: str,
        expiration_ms: int,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO datapilot_google_watch_channels (
                        channel_id, account_id, resource_id, webhook_token_hash, expiration_ms, active, created_at, updated_at
                    ) VALUES (:cid, :aid, :rid, :tok, :exp, 1, :ts, :ts)
                    """
                ),
                {
                    "cid": channel_id,
                    "aid": account_id,
                    "rid": resource_id,
                    "tok": _hash_secret(webhook_token),
                    "exp": int(expiration_ms),
                    "ts": now,
                },
            )

    async def validate_webhook_channel(
        self,
        *,
        channel_id: str,
        resource_id: str,
        webhook_token: str,
        engine: AsyncEngine | None = None,
    ) -> str | None:
        """Return account_id if the webhook channel + resource_id + token are valid and active."""
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        async with target.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT account_id, resource_id, webhook_token_hash, active "
                        "FROM datapilot_google_watch_channels WHERE channel_id = :cid"
                    ),
                    {"cid": channel_id},
                )
            ).first()
        if row is None or not row[3]:
            return None
        if row[1] != resource_id:
            return None
        if row[2] != _hash_secret(webhook_token):
            return None
        return str(row[0])

    async def list_active_watch_channels_for_account(
        self,
        account_id: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> list[dict[str, Any]]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT channel_id, resource_id FROM datapilot_google_watch_channels "
                        "WHERE account_id = :aid AND active = 1"
                    ),
                    {"aid": account_id},
                )
            ).fetchall()
        return [{"channel_id": r[0], "resource_id": r[1]} for r in rows]

    async def deactivate_watch_channel(
        self,
        channel_id: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            await conn.execute(
                text("UPDATE datapilot_google_watch_channels SET active = 0, updated_at = :ts WHERE channel_id = :cid"),
                {"cid": channel_id, "ts": now},
            )

    async def list_expiring_watch_channels(
        self,
        *,
        within_seconds: int = 86400,
        engine: AsyncEngine | None = None,
    ) -> list[dict[str, Any]]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        cutoff_ms = int((datetime.now(timezone.utc) + timedelta(seconds=within_seconds)).timestamp() * 1000)
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT channel_id, account_id, resource_id, expiration_ms "
                        "FROM datapilot_google_watch_channels WHERE active = 1 AND expiration_ms <= :cutoff"
                    ),
                    {"cutoff": cutoff_ms},
                )
            ).fetchall()
        return [
            {"channel_id": r[0], "account_id": r[1], "resource_id": r[2], "expiration_ms": int(r[3])}
            for r in rows
        ]

    async def create_or_get_sheet_connection(
        self,
        *,
        account_id: str,
        user_id: str,
        workspace: str,
        spreadsheet_id: str,
        spreadsheet_name: str,
        selected_tab_ids: list[int],
        selected_tab_names: list[str],
        dataset_slug: str,
        target_schema: str,
        engine: AsyncEngine | None = None,
    ) -> GoogleSheetConnectionPublic:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc)

        async with target.begin() as conn:
            existing = (
                await conn.execute(
                    text(
                        "SELECT connection_id FROM datapilot_google_sheet_connections "
                        "WHERE user_id = :uid AND workspace = :ws AND spreadsheet_id = :sid AND sync_status != :disc"
                    ),
                    {"uid": user_id, "ws": workspace, "sid": spreadsheet_id, "disc": GoogleSyncStatus.DISCONNECTED.value},
                )
            ).first()
            if existing is not None:
                cid = existing[0]
                await conn.execute(
                    text(
                        "UPDATE datapilot_google_sheet_connections "
                        "SET account_id = :aid, spreadsheet_name = :sname, selected_tab_ids_json = :tids, "
                        "selected_tab_names_json = :tnames, updated_at = :ts WHERE connection_id = :cid"
                    ),
                    {
                        "aid": account_id,
                        "sname": spreadsheet_name,
                        "tids": json.dumps(selected_tab_ids),
                        "tnames": json.dumps(selected_tab_names),
                        "ts": now.isoformat(),
                        "cid": cid,
                    },
                )
            else:
                cid = f"gsconn_{uuid4().hex[:12]}"
                await conn.execute(
                    text(
                        """
                        INSERT INTO datapilot_google_sheet_connections (
                            connection_id, account_id, user_id, workspace, spreadsheet_id, spreadsheet_name,
                            selected_tab_ids_json, selected_tab_names_json, dataset_slug, target_schema,
                            sync_status, pending_changes_count, retry_count, sync_enabled, schema_version,
                            metadata_json, created_at, updated_at
                        ) VALUES (
                            :cid, :aid, :uid, :ws, :sid, :sname,
                            :tids, :tnames, :slug, :tschema,
                            :status, 0, 0, 1, 1, '{}', :ts, :ts
                        )
                        """
                    ),
                    {
                        "cid": cid,
                        "aid": account_id,
                        "uid": user_id,
                        "ws": workspace,
                        "sid": spreadsheet_id,
                        "sname": spreadsheet_name,
                        "tids": json.dumps(selected_tab_ids),
                        "tnames": json.dumps(selected_tab_names),
                        "slug": dataset_slug,
                        "tschema": target_schema,
                        "status": GoogleSyncStatus.PENDING_INITIAL.value,
                        "ts": now.isoformat(),
                    },
                )
        conn_obj = await self.get_sheet_connection(cid, engine=target)
        assert conn_obj is not None
        return conn_obj

    def _row_to_sheet_conn(self, r: Any) -> GoogleSheetConnectionPublic:
        return GoogleSheetConnectionPublic(
            connection_id=r[0],
            account_id=r[1],
            user_id=r[2],
            workspace=r[3],
            spreadsheet_id=r[4],
            spreadsheet_name=r[5],
            selected_tab_ids=json.loads(r[6]),
            selected_tab_names=json.loads(r[7]),
            dataset_slug=r[8],
            target_schema=r[9],
            initial_job_id=r[10],
            last_successful_sync_at=datetime.fromisoformat(r[11]) if r[11] else None,
            last_observed_version=r[12],
            last_snapshot_hash=r[13],
            sync_status=GoogleSyncStatus(r[14]),
            pending_changes_count=int(r[15]),
            retry_count=int(r[16]),
            last_error=r[17],
            sync_enabled=bool(r[18]),
            schema_version=int(r[19]),
            metadata=json.loads(r[20] or "{}"),
            created_at=datetime.fromisoformat(r[21]),
            updated_at=datetime.fromisoformat(r[22]),
        )

    _CONN_COLS = (
        "connection_id, account_id, user_id, workspace, spreadsheet_id, spreadsheet_name, "
        "selected_tab_ids_json, selected_tab_names_json, dataset_slug, target_schema, "
        "initial_job_id, last_successful_sync_at, last_observed_version, last_snapshot_hash, "
        "sync_status, pending_changes_count, retry_count, last_error, sync_enabled, schema_version, "
        "metadata_json, created_at, updated_at"
    )

    async def get_sheet_connection(
        self,
        connection_id: str,
        *,
        user_id: str | None = None,
        workspace: str | None = None,
        engine: AsyncEngine | None = None,
    ) -> GoogleSheetConnectionPublic | None:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        sql = f"SELECT {self._CONN_COLS} FROM datapilot_google_sheet_connections WHERE connection_id = :cid"
        params: dict[str, Any] = {"cid": connection_id}
        if user_id is not None:
            sql += " AND user_id = :uid"
            params["uid"] = user_id
        if workspace is not None:
            sql += " AND workspace = :ws"
            params["ws"] = workspace
        async with target.connect() as conn:
            row = (await conn.execute(text(sql), params)).first()
        return self._row_to_sheet_conn(row) if row else None

    async def list_sheet_connections(
        self,
        *,
        user_id: str,
        workspace: str,
        engine: AsyncEngine | None = None,
    ) -> list[GoogleSheetConnectionPublic]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {self._CONN_COLS} FROM datapilot_google_sheet_connections "
                        "WHERE user_id = :uid AND workspace = :ws ORDER BY updated_at DESC"
                    ),
                    {"uid": user_id, "ws": workspace},
                )
            ).fetchall()
        return [self._row_to_sheet_conn(r) for r in rows]

    async def record_drive_changes(
        self,
        *,
        account_id: str,
        changes: list[dict[str, Any]],
        new_page_token: str | None = None,
        engine: AsyncEngine | None = None,
    ) -> int:
        """Persist Drive change events to journal and mark matching Sheets connections dirty BEFORE advancing page_token."""
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc).isoformat()
        recorded = 0

        async with target.begin() as conn:
            for ch in changes:
                file_id = ch.get("fileId") or (ch.get("file") or {}).get("id")
                if not file_id:
                    continue
                removed = bool(ch.get("removed") or (ch.get("file") or {}).get("trashed"))
                obs_ver = str((ch.get("file") or {}).get("version") or (ch.get("file") or {}).get("modifiedTime") or ch.get("time") or "")
                event_id = hashlib.sha256(f"{account_id}:{file_id}:{obs_ver}:{removed}".encode("utf-8")).hexdigest()[:24]

                exists = (
                    await conn.execute(
                        text("SELECT event_id FROM datapilot_google_change_journal WHERE event_id = :eid"),
                        {"eid": event_id},
                    )
                ).first()
                if exists is not None:
                    continue

                await conn.execute(
                    text(
                        """
                        INSERT INTO datapilot_google_change_journal (
                            event_id, account_id, spreadsheet_id, change_type, observed_version, removed, processed, recorded_at
                        ) VALUES (:eid, :aid, :sid, :ctype, :ver, :rem, 0, :ts)
                        """
                    ),
                    {
                        "eid": event_id,
                        "aid": account_id,
                        "sid": file_id,
                        "ctype": "removed" if removed else "modified",
                        "ver": obs_ver,
                        "rem": 1 if removed else 0,
                        "ts": now,
                    },
                )
                recorded += 1

                if removed:
                    await conn.execute(
                        text(
                            "UPDATE datapilot_google_sheet_connections "
                            "SET sync_status = :st, last_error = 'Spreadsheet was removed or trashed in Google Drive.', updated_at = :ts "
                            "WHERE account_id = :aid AND spreadsheet_id = :sid"
                        ),
                        {"st": GoogleSyncStatus.DISCONNECTED.value, "ts": now, "aid": account_id, "sid": file_id},
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE datapilot_google_sheet_connections "
                            "SET sync_status = CASE WHEN sync_status = 'syncing' THEN 'syncing' ELSE 'dirty' END, "
                            "pending_changes_count = pending_changes_count + 1, "
                            "last_observed_version = :ver, "
                            "dirty_since = COALESCE(dirty_since, :ts), "
                            "next_retry_at = NULL, "
                            "updated_at = :ts "
                            "WHERE account_id = :aid AND spreadsheet_id = :sid AND sync_enabled = 1"
                        ),
                        {"ver": obs_ver or None, "ts": now, "aid": account_id, "sid": file_id},
                    )

            if new_page_token:
                await conn.execute(
                    text("UPDATE datapilot_google_accounts SET changes_page_token = :pt, updated_at = :ts WHERE account_id = :aid"),
                    {"aid": account_id, "pt": new_page_token, "ts": now},
                )
        return recorded

    async def mark_connection_dirty(
        self,
        connection_id: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE datapilot_google_sheet_connections "
                    "SET sync_status = 'dirty', pending_changes_count = pending_changes_count + 1, "
                    "dirty_since = COALESCE(dirty_since, :ts), next_retry_at = NULL, updated_at = :ts "
                    "WHERE connection_id = :cid AND sync_enabled = 1"
                ),
                {"cid": connection_id, "ts": now},
            )

    async def recover_stuck_syncing(self, *, engine: AsyncEngine | None = None) -> int:
        """Recover any connections left in 'syncing' state after an unexpected server restart."""
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            res = await conn.execute(
                text(
                    "UPDATE datapilot_google_sheet_connections "
                    "SET sync_status = 'dirty', pending_changes_count = CASE WHEN pending_changes_count = 0 THEN 1 ELSE pending_changes_count END, "
                    "dirty_since = COALESCE(dirty_since, :ts), updated_at = :ts "
                    "WHERE sync_status = 'syncing' AND sync_enabled = 1"
                ),
                {"ts": now},
            )
            return int(res.rowcount or 0)

    async def list_active_account_ids(self, *, engine: AsyncEngine | None = None) -> list[str]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT account_id FROM datapilot_google_accounts WHERE status = 'active'")
                )
            ).fetchall()
        return [str(r[0]) for r in rows]

    async def claim_due_dirty_connections(
        self,
        *,
        debounce_seconds: float,
        limit: int,
        engine: AsyncEngine | None = None,
    ) -> list[GoogleSheetConnectionPublic]:
        """Atomically claim due dirty connections across workers/instances."""
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc)
        debounce_cutoff = (now - timedelta(seconds=debounce_seconds)).isoformat()
        now_iso = now.isoformat()
        claimed: list[GoogleSheetConnectionPublic] = []
        is_pg = target.dialect.name == "postgresql"

        async with target.begin() as conn:
            lock_clause = " FOR UPDATE SKIP LOCKED" if is_pg else ""
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {self._CONN_COLS} FROM datapilot_google_sheet_connections "
                        "WHERE sync_enabled = 1 AND sync_status = 'dirty' "
                        "AND (dirty_since IS NULL OR dirty_since <= :deb) "
                        "AND (next_retry_at IS NULL OR next_retry_at <= :now) "
                        f"ORDER BY updated_at ASC LIMIT :lim{lock_clause}"
                    ),
                    {"deb": debounce_cutoff, "now": now_iso, "lim": limit},
                )
            ).fetchall()
            for r in rows:
                cid = r[0]
                upd = await conn.execute(
                    text(
                        "UPDATE datapilot_google_sheet_connections "
                        "SET sync_status = 'syncing', updated_at = :ts "
                        "WHERE connection_id = :cid AND sync_status = 'dirty' AND sync_enabled = 1"
                    ),
                    {"cid": cid, "ts": now_iso},
                )
                if upd.rowcount == 1:
                    obj = self._row_to_sheet_conn(r)
                    obj.sync_status = GoogleSyncStatus.SYNCING
                    claimed.append(obj)
        return claimed

    async def try_claim_connection(
        self,
        connection_id: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> GoogleSheetConnectionPublic | None:
        """Atomically claim a specific connection for sync if it is not already syncing."""
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now_iso = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            upd = await conn.execute(
                text(
                    "UPDATE datapilot_google_sheet_connections "
                    "SET sync_status = 'syncing', updated_at = :ts "
                    "WHERE connection_id = :cid AND sync_status != 'syncing' AND sync_status != 'disconnected'"
                ),
                {"cid": connection_id, "ts": now_iso},
            )
            if upd.rowcount != 1:
                return None
            row = (
                await conn.execute(
                    text(f"SELECT {self._CONN_COLS} FROM datapilot_google_sheet_connections WHERE connection_id = :cid"),
                    {"cid": connection_id},
                )
            ).first()
        return self._row_to_sheet_conn(row) if row else None

    async def list_due_dirty_connections(
        self,
        *,
        debounce_seconds: float,
        limit: int,
        engine: AsyncEngine | None = None,
    ) -> list[GoogleSheetConnectionPublic]:
        target = engine or app_engine
        await ensure_google_drive_tables(target)
        now = datetime.now(timezone.utc)
        debounce_cutoff = (now - timedelta(seconds=debounce_seconds)).isoformat()
        now_iso = now.isoformat()
        async with target.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        f"SELECT {self._CONN_COLS} FROM datapilot_google_sheet_connections "
                        "WHERE sync_enabled = 1 AND sync_status = 'dirty' "
                        "AND (dirty_since IS NULL OR dirty_since <= :deb) "
                        "AND (next_retry_at IS NULL OR next_retry_at <= :now) "
                        "ORDER BY updated_at ASC LIMIT :lim"
                    ),
                    {"deb": debounce_cutoff, "now": now_iso, "lim": limit},
                )
            ).fetchall()
        return [self._row_to_sheet_conn(r) for r in rows]

    async def update_sync_outcome(
        self,
        connection_id: str,
        *,
        status: GoogleSyncStatus,
        initial_job_id: str | None = None,
        snapshot_hash: str | None = None,
        spreadsheet_name: str | None = None,
        selected_tab_ids: list[int] | None = None,
        selected_tab_names: list[str] | None = None,
        observed_version: str | None = None,
        error: str | None = None,
        retry_count: int = 0,
        next_retry_at: datetime | None = None,
        consumed_pending: int = 0,
        bump_schema_version: bool = False,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT pending_changes_count, schema_version FROM datapilot_google_sheet_connections WHERE connection_id = :cid"),
                    {"cid": connection_id},
                )
            ).first()
            if row is None:
                return
            current_pending = int(row[0] or 0)
            remaining_pending = max(0, current_pending - consumed_pending)
            # If new edits arrived while syncing, keep it dirty so they are never lost!
            effective_status = (
                GoogleSyncStatus.DIRTY
                if (status == GoogleSyncStatus.SYNCED and remaining_pending > 0)
                else status
            )
            next_schema_ver = int(row[1] or 1) + (1 if bump_schema_version else 0)

            updates = [
                "sync_status = :st",
                "pending_changes_count = :rem",
                "retry_count = :rc",
                "next_retry_at = :nra",
                "last_error = :err",
                "schema_version = :sver",
                "updated_at = :ts",
            ]
            params: dict[str, Any] = {
                "cid": connection_id,
                "st": effective_status.value,
                "rem": remaining_pending,
                "rc": retry_count,
                "nra": next_retry_at.isoformat() if next_retry_at else None,
                "err": error,
                "sver": next_schema_ver,
                "ts": now,
            }
            if status == GoogleSyncStatus.SYNCED:
                updates.append("last_successful_sync_at = :lsync")
                params["lsync"] = now
                if remaining_pending == 0:
                    updates.append("dirty_since = NULL")
            if initial_job_id is not None:
                updates.append("initial_job_id = :ijid")
                params["ijid"] = initial_job_id
            if snapshot_hash is not None:
                updates.append("last_snapshot_hash = :shash")
                params["shash"] = snapshot_hash
            if spreadsheet_name is not None:
                updates.append("spreadsheet_name = :sname")
                params["sname"] = spreadsheet_name
            if selected_tab_ids is not None:
                updates.append("selected_tab_ids_json = :tids")
                params["tids"] = json.dumps(selected_tab_ids)
            if selected_tab_names is not None:
                updates.append("selected_tab_names_json = :tnames")
                params["tnames"] = json.dumps(selected_tab_names)
            if observed_version is not None:
                updates.append("last_observed_version = :over")
                params["over"] = observed_version

            await conn.execute(
                text(f"UPDATE datapilot_google_sheet_connections SET {', '.join(updates)} WHERE connection_id = :cid"),
                params,
            )

    async def mark_journal_entries_processed(
        self,
        account_id: str,
        spreadsheet_id: str,
        *,
        up_to_iso: str,
        engine: AsyncEngine | None = None,
    ) -> int:
        """Mark change journal entries up to sync-start timestamp as processed after successful reconciliation."""
        target = engine or app_engine
        async with target.begin() as conn:
            res = await conn.execute(
                text(
                    "UPDATE datapilot_google_change_journal SET processed = 1 "
                    "WHERE account_id = :aid AND spreadsheet_id = :sid AND processed = 0 AND recorded_at <= :upto"
                ),
                {"aid": account_id, "sid": spreadsheet_id, "upto": up_to_iso},
            )
            return int(res.rowcount or 0)

    async def update_sheet_connection_settings(
        self,
        connection_id: str,
        *,
        selected_tab_ids: list[int] | None = None,
        selected_tab_names: list[str] | None = None,
        sync_enabled: bool | None = None,
        engine: AsyncEngine | None = None,
    ) -> GoogleSheetConnectionPublic | None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        updates = ["updated_at = :ts"]
        params: dict[str, Any] = {"cid": connection_id, "ts": now}
        if selected_tab_ids is not None and selected_tab_names is not None:
            updates.extend([
                "selected_tab_ids_json = :tids",
                "selected_tab_names_json = :tnames",
                "sync_status = 'dirty'",
                "pending_changes_count = pending_changes_count + 1",
                "dirty_since = COALESCE(dirty_since, :ts)",
            ])
            params["tids"] = json.dumps(selected_tab_ids)
            params["tnames"] = json.dumps(selected_tab_names)
        if sync_enabled is not None:
            updates.append("sync_enabled = :en")
            params["en"] = 1 if sync_enabled else 0
        async with target.begin() as conn:
            await conn.execute(
                text(f"UPDATE datapilot_google_sheet_connections SET {', '.join(updates)} WHERE connection_id = :cid"),
                params,
            )
        return await self.get_sheet_connection(connection_id, engine=target)

    async def disconnect_sheet_connection(
        self,
        connection_id: str,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        target = engine or app_engine
        now = datetime.now(timezone.utc).isoformat()
        async with target.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE datapilot_google_sheet_connections "
                    "SET sync_status = :st, sync_enabled = 0, updated_at = :ts WHERE connection_id = :cid"
                ),
                {"st": GoogleSyncStatus.DISCONNECTED.value, "ts": now, "cid": connection_id},
            )


google_drive_store = GoogleDriveStore()
