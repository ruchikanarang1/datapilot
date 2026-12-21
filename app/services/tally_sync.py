from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import text

from app.db.engine import app_engine

logger = structlog.get_logger(__name__)


class TallySyncError(ValueError):
    pass


def verify_signature(timestamp: str, body: bytes, signature: str, secret: str, *, now: int | None = None) -> None:
    try:
        sent_at = int(timestamp)
    except (TypeError, ValueError) as exc:
        raise TallySyncError("Invalid connector timestamp.") from exc
    current = int(time.time()) if now is None else now
    if abs(current - sent_at) > 300:
        raise TallySyncError("Connector request expired; check the local machine clock.")
    signed = timestamp.encode("ascii") + b"." + body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        raise TallySyncError("Invalid connector signature.")


async def initialize_tally_sync_store() -> None:
    async with app_engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS datapilot_tally_events (
                company_guid TEXT NOT NULL, event_id TEXT NOT NULL, connection_id TEXT NOT NULL,
                object_type TEXT NOT NULL, action TEXT NOT NULL, source_id TEXT NOT NULL,
                alteration_id BIGINT, occurred_at TEXT, payload_json TEXT NOT NULL, received_at TEXT NOT NULL,
                PRIMARY KEY (company_guid, event_id)
            )
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_tally_events_connection
            ON datapilot_tally_events (connection_id, received_at)
        """))
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS datapilot_tally_sync_state (
                connection_id TEXT PRIMARY KEY, company_guid TEXT NOT NULL,
                last_alteration_id BIGINT NOT NULL DEFAULT 0, last_received_at TEXT NOT NULL,
                last_event_count INTEGER NOT NULL DEFAULT 0
            )
        """))


async def accept_tally_batch(*, connection_id: str, company_guid: str, cursor: int,
                             changes: list[dict[str, Any]]) -> dict[str, Any]:
    if not company_guid.strip():
        raise TallySyncError("company_guid is required.")
    if cursor < 0:
        raise TallySyncError("cursor must be non-negative.")
    if len(changes) > 500:
        raise TallySyncError("A batch may contain at most 500 changes.")

    now = datetime.now(timezone.utc).isoformat()
    accepted = duplicates = 0
    async with app_engine.begin() as conn:
        for item in changes:
            required = ("event_id", "object_type", "action", "source_id")
            if any(not str(item.get(key, "")).strip() for key in required):
                raise TallySyncError("Each change requires event_id, object_type, action and source_id.")
            result = await conn.execute(text("""
                INSERT INTO datapilot_tally_events
                (company_guid, event_id, connection_id, object_type, action, source_id,
                 alteration_id, occurred_at, payload_json, received_at)
                VALUES (:company_guid, :event_id, :connection_id, :object_type, :action,
                        :source_id, :alteration_id, :occurred_at, :payload_json, :received_at)
                ON CONFLICT (company_guid, event_id) DO NOTHING
            """), {
                "company_guid": company_guid, "event_id": str(item["event_id"]),
                "connection_id": connection_id, "object_type": str(item["object_type"]),
                "action": str(item["action"]), "source_id": str(item["source_id"]),
                "alteration_id": int(item["alteration_id"]) if item.get("alteration_id") is not None else None,
                "occurred_at": item.get("occurred_at"),
                "payload_json": json.dumps(item.get("payload", {}), ensure_ascii=False, default=str),
                "received_at": now,
            })
            if result.rowcount:
                accepted += 1
            else:
                duplicates += 1

        await conn.execute(text("""
            INSERT INTO datapilot_tally_sync_state
            (connection_id, company_guid, last_alteration_id, last_received_at, last_event_count)
            VALUES (:connection_id, :company_guid, :cursor, :received_at, :event_count)
            ON CONFLICT (connection_id) DO UPDATE SET
                company_guid = EXCLUDED.company_guid,
                last_alteration_id = CASE
                    WHEN datapilot_tally_sync_state.company_guid = EXCLUDED.company_guid
                    THEN CASE WHEN datapilot_tally_sync_state.last_alteration_id > EXCLUDED.last_alteration_id THEN datapilot_tally_sync_state.last_alteration_id ELSE EXCLUDED.last_alteration_id END
                    ELSE EXCLUDED.last_alteration_id END,
                last_received_at = EXCLUDED.last_received_at,
                last_event_count = EXCLUDED.last_event_count
        """), {"connection_id": connection_id, "company_guid": company_guid,
               "cursor": cursor, "received_at": now, "event_count": accepted})

        state = (await conn.execute(text("""
            SELECT company_guid, last_alteration_id, last_received_at
            FROM datapilot_tally_sync_state WHERE connection_id = :connection_id
        """), {"connection_id": connection_id})).mappings().one()

    logger.info("tally_change_batch_accepted", connection_id=connection_id,
                accepted=accepted, duplicates=duplicates, cursor=state["last_alteration_id"])
    return {"connection_id": connection_id, "accepted": accepted, "duplicates": duplicates,
            "cursor": int(state["last_alteration_id"]), "last_received_at": state["last_received_at"],
            "status": "durably_received"}


async def get_tally_sync_status(connection_id: str) -> dict[str, Any] | None:
    async with app_engine.connect() as conn:
        row = (await conn.execute(text("""
            SELECT company_guid, last_alteration_id, last_received_at, last_event_count
            FROM datapilot_tally_sync_state WHERE connection_id = :connection_id
        """), {"connection_id": connection_id})).mappings().first()
        if row is None:
            return None
        count = (await conn.execute(text("""
            SELECT COUNT(*) FROM datapilot_tally_events WHERE connection_id = :connection_id
        """), {"connection_id": connection_id})).scalar_one()
    return {"connection_id": connection_id, "company_guid": row["company_guid"],
            "last_alteration_id": int(row["last_alteration_id"]),
            "last_received_at": row["last_received_at"],
            "last_batch_event_count": int(row["last_event_count"]),
            "durably_stored_events": int(count)}
