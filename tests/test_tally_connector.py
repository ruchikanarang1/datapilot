from __future__ import annotations

import hashlib
import hmac
import importlib.util
import os
from pathlib import Path

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.services.tally_sync import TallySyncError, verify_signature


def test_tally_connector_parses_vouchers_and_builds_stable_event_ids():
    path = Path(__file__).parents[1] / "scripts" / "tally_connector.py"
    spec = importlib.util.spec_from_file_location("tally_connector", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    xml = """<ENVELOPE><BODY><DATA><COLLECTION>
      <VOUCHER><GUID>guid-1</GUID><ALTERID>17</ALTERID>
      <DATE>20261216</DATE><VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>
      <VOUCHERNUMBER>101</VOUCHERNUMBER><ISCancelled>No</ISCancelled></VOUCHER>
    </COLLECTION></DATA></BODY></ENVELOPE>"""
    first = module.parse_vouchers(xml, "company-1")
    second = module.parse_vouchers(xml, "company-1")
    assert len(first) == 1
    assert first[0]["source_id"] == "guid-1"
    assert first[0]["alteration_id"] == 17
    assert first[0]["event_id"] == second[0]["event_id"]
    assert first[0]["action"] == "upsert"


def test_tally_signature_accepts_valid_and_rejects_invalid_or_expired():
    secret = "test-secret"
    timestamp = "1000"
    body = b'{"changes":[]}'
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    verify_signature(timestamp, body, signature, secret, now=1000)
    with pytest.raises(TallySyncError):
        verify_signature(timestamp, body, "bad", secret, now=1000)
    with pytest.raises(TallySyncError):
        verify_signature(timestamp, body, signature, secret, now=1400)
