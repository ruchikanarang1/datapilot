from __future__ import annotations

import pytest

from app.services.ingestion.excel_parser import parse_uploaded_file


def _tally_xml() -> bytes:
    return b"""<?xml version="1.0" encoding="UTF-8"?>
    <ENVELOPE>
      <HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER>
      <BODY><DATA>
        <TALLYMESSAGE>
          <LEDGER NAME="Apex Traders" ACTION="Create">
            <GUID>ledger-guid-1</GUID><NAME>Apex Traders</NAME>
            <PARENT>Sundry Debtors</PARENT><OPENINGBALANCE>1000.00</OPENINGBALANCE>
          </LEDGER>
          <VOUCHER VCHTYPE="Sales" ACTION="Create">
            <DATE>20261201</DATE><GUID>voucher-guid-1</GUID><ALTERID>88</ALTERID>
            <VOUCHERNUMBER>INV-001</VOUCHERNUMBER><PARTYLEDGERNAME>Apex Traders</PARTYLEDGERNAME>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Sales</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>1000.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Output CGST</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>90.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLINVENTORYENTRIES.LIST>
              <STOCKITEMNAME>Steel Bottle</STOCKITEMNAME><BILLEDQTY>10 Nos</BILLEDQTY><AMOUNT>1000.00</AMOUNT>
            </ALLINVENTORYENTRIES.LIST>
          </VOUCHER>
        </TALLYMESSAGE>
      </DATA></BODY>
    </ENVELOPE>"""


def test_tally_xml_import_creates_master_voucher_and_child_entry_sheets():
    sheets = parse_uploaded_file(_tally_xml(), "company_export.xml")
    by_name = {sheet.sheet_name: sheet for sheet in sheets}
    assert {"ledger", "voucher", "voucher_ledger_entries", "voucher_inventory_entries"} <= set(by_name)

    ledger = by_name["ledger"]
    assert len(ledger.rows) == 1
    ledger_row = dict(zip(ledger.headers, ledger.rows[0]))
    assert ledger_row["NAME"] == "Apex Traders"
    assert ledger_row["PARENT"] == "Sundry Debtors"

    voucher = by_name["voucher"]
    voucher_row = dict(zip(voucher.headers, voucher.rows[0]))
    assert voucher_row["GUID"] == "voucher-guid-1"
    assert voucher_row["ALTERID"] == "88"
    assert voucher_row["ATTR_VCHTYPE"] == "Sales"

    ledger_entries = by_name["voucher_ledger_entries"]
    assert len(ledger_entries.rows) == 2
    assert all("voucher-guid-1" == dict(zip(ledger_entries.headers, row))["voucher_source_id"] for row in ledger_entries.rows)

    inventory_entries = by_name["voucher_inventory_entries"]
    assert len(inventory_entries.rows) == 1
    inventory_row = dict(zip(inventory_entries.headers, inventory_entries.rows[0]))
    assert inventory_row["STOCKITEMNAME"] == "Steel Bottle"


def test_tally_xml_import_rejects_invalid_and_failed_export_xml():
    with pytest.raises(ValueError, match="Invalid Tally XML"):
        parse_uploaded_file(b"<ENVELOPE>", "broken.xml")
    failed = b"<ENVELOPE><HEADER><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>Bad export</LINEERROR></DATA></BODY></ENVELOPE>"
    with pytest.raises(ValueError, match="reports failure"):
        parse_uploaded_file(failed, "failed.xml")


def test_tally_xml_import_rejects_entity_declarations():
    payload = b'<!DOCTYPE x [<!ENTITY a "boom">]><ENVELOPE>&a;</ENVELOPE>'
    with pytest.raises(ValueError, match="DTD/entities"):
        parse_uploaded_file(payload, "unsafe.xml")


@pytest.mark.asyncio
async def test_tally_xml_files_run_through_standard_ingestion_pipeline(tmp_path):
    import os
    from sqlalchemy.ext.asyncio import create_async_engine

    os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
    os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
    os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1/test")
    os.environ.setdefault("GOOGLE_API_KEY", "test-key")

    from app.schemas.ingestion import ETLJobStatus
    from app.services.ingestion.pipeline import job_store, run_ingestion_pipeline

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tally_analytics.db'}")
    report = job_store.create("tally_xml_smoke")
    result = await run_ingestion_pipeline(
        report.job_id,
        [("tally_company.xml", _tally_xml())],
        use_llm=False,
        target_engine=engine,
    )
    assert result.status == ETLJobStatus.COMPLETED, result.error
    assert result.sheets_processed >= 3
    assert result.total_rows_loaded >= 4
    await engine.dispose()
