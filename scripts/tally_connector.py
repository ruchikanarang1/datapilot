"""Local DataPilot -> TallyPrime incremental connector.

Requires integrations/tally/DataPilot.tdl loaded in TallyPrime. Polls Tally locally,
persists its acknowledged cursor in SQLite, and pushes signed batches over HTTPS.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import httpx

LOG = logging.getLogger("datapilot.tally_connector")

TALLY_REQUEST = """<?xml version="1.0" encoding="UTF-8"?>
<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>EXPORT</TALLYREQUEST>
<TYPE>COLLECTION</TYPE><ID>DataPilotChangedVouchers</ID></HEADER>
<BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
<SVFromAlterID>{last_alter_id}</SVFromAlterID></STATICVARIABLES></DESC></BODY></ENVELOPE>
"""


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].upper()


def child_text(node: ET.Element, name: str) -> str | None:
    for child in node.iter():
        if local_name(child.tag) == name.upper() and child.text:
            return child.text.strip()
    return None


def element_value(node: ET.Element):
    children = list(node)
    if not children:
        return (node.text or "").strip()
    result = {}
    for child in children:
        key = local_name(child.tag)
        value = element_value(child)
        if key in result:
            if not isinstance(result[key], list):
                result[key] = [result[key]]
            result[key].append(value)
        else:
            result[key] = value
    text_value = (node.text or "").strip()
    if text_value:
        result["_text"] = text_value
    return result


def parse_vouchers(xml_text: str, company_guid: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    vouchers = []
    for node in root.iter():
        if local_name(node.tag) != "VOUCHER":
            continue
        guid = child_text(node, "GUID") or child_text(node, "MASTERID")
        aid_raw = child_text(node, "ALTERID")
        if not guid or not aid_raw:
            continue
        try:
            aid = int(aid_raw)
        except ValueError:
            continue
        payload = element_value(node)
        payload["GUID"], payload["ALTERID"] = guid, aid
        event_id = hashlib.sha256(f"{company_guid}:{guid}:{aid}".encode()).hexdigest()
        cancelled = (str(payload.get("ISCANCELLED") or "")).lower() in {"yes", "true", "1"}
        vouchers.append({"event_id": event_id, "object_type": "voucher",
            "action": "cancelled" if cancelled else "upsert", "source_id": guid,
            "alteration_id": aid, "occurred_at": datetime.now(timezone.utc).isoformat(),
            "payload": payload})
    return vouchers


def open_state(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS connector_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    return conn


def get_cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM connector_state WHERE key='last_alter_id'").fetchone()
    return int(row[0]) if row else 0


def save_cursor(conn: sqlite3.Connection, cursor: int) -> None:
    conn.execute("""INSERT INTO connector_state(key,value) VALUES('last_alter_id',?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(cursor),))
    conn.commit()


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def run(args: argparse.Namespace) -> None:
    state = open_state(Path(args.state_file))
    with httpx.Client(timeout=args.timeout) as client:
        LOG.info("Starting Tally poller at %s; interval=%ss", args.tally_url, args.poll_seconds)
        while True:
            cursor = get_cursor(state)
            try:
                response = client.post(args.tally_url, content=TALLY_REQUEST.format(last_alter_id=cursor),
                    headers={"Content-Type": "text/xml; charset=utf-8"})
                response.raise_for_status()
                changes = parse_vouchers(response.text, args.company_guid)
                if changes:
                    next_cursor = max(int(c["alteration_id"]) for c in changes)
                    body = json.dumps({"company_guid": args.company_guid, "cursor": next_cursor,
                        "changes": changes}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    timestamp = str(int(time.time()))
                    pushed = client.post(f"{args.datapilot_url.rstrip('/')}/integrations/tally/{args.connection_id}/changes",
                        content=body, headers={"Content-Type": "application/json",
                        "X-DataPilot-Timestamp": timestamp,
                        "X-DataPilot-Signature": sign(args.secret, timestamp, body)})
                    pushed.raise_for_status()
                    ack = pushed.json()
                    save_cursor(state, int(ack["cursor"]))
                    LOG.info("Synced %s vouchers; cursor=%s", ack["accepted"], ack["cursor"])
                else:
                    LOG.debug("No voucher changes after AlterID %s", cursor)
            except Exception:
                LOG.exception("Sync attempt failed; cursor remains %s and will retry", cursor)
            time.sleep(args.poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Incremental TallyPrime connector for DataPilot")
    parser.add_argument("--tally-url", default="http://127.0.0.1:9000")
    parser.add_argument("--datapilot-url", required=True)
    parser.add_argument("--connection-id", required=True)
    parser.add_argument("--company-guid", required=True)
    parser.add_argument("--secret", required=True)
    parser.add_argument("--state-file", default="data/tally_connector/state.sqlite3")
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--timeout", type=int, default=20)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.poll_seconds < 5:
        parser.error("--poll-seconds must be at least 5")
    run(args)


if __name__ == "__main__":
    main()
