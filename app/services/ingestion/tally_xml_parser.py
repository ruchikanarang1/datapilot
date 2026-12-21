from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any

from app.services.ingestion.excel_parser import ParsedSheet

_TALLY_OBJECT_TAGS = {
    "VOUCHER", "LEDGER", "GROUP", "STOCKITEM", "STOCKGROUP",
    "STOCKCATEGORY", "UNIT", "COSTCENTRE", "COSTCATEGORY",
    "GODOWN", "CURRENCY", "BUDGET", "EMPLOYEE", "PAYHEAD",
}
_MAX_XML_BYTES = 50 * 1024 * 1024


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].upper()


def _text(node: ET.Element, *names: str) -> str | None:
    wanted = {n.upper() for n in names}
    for child in node.iter():
        if _local(child.tag) in wanted and child.text and child.text.strip():
            return child.text.strip()
    return None


def _flatten_object(node: ET.Element) -> dict[str, Any]:
    """Flatten scalar Tally fields while retaining repeated/nested structures as JSON."""
    result: dict[str, Any] = {}
    repeated: dict[str, list[Any]] = defaultdict(list)

    def walk(parent: ET.Element, prefix: str = "") -> None:
        counts: dict[str, int] = defaultdict(int)
        for child in list(parent):
            name = _local(child.tag)
            counts[name] += 1
            key = f"{prefix}{name}"
            if counts[name] > 1:
                key = f"{key}_{counts[name]}"
            children = list(child)
            value = (child.text or "").strip()
            if children:
                # Preserve complex/repeated structures in a lossless JSON field.
                repeated[key].append(_flatten_object(child))
            elif value:
                result[key] = value
            for attr, attr_value in child.attrib.items():
                result[f"{key}_ATTR_{_local(attr)}"] = attr_value
        for key, values in repeated.items():
            result[key] = json.dumps(values, ensure_ascii=False) if len(values) > 1 else json.dumps(values[0], ensure_ascii=False)

    # Tally object attributes (e.g. VOUCHER VCHTYPE="Sales" ACTION="Create")
    for attr, value in node.attrib.items():
        result[f"ATTR_{_local(attr)}"] = value
    walk(node)
    return result


def _direct_child_text(node: ET.Element, name: str) -> str | None:
    for child in list(node):
        if _local(child.tag) == name.upper() and child.text:
            return child.text.strip()
    return None


def _extract_voucher_children(node: ET.Element, voucher_id: str, source_file: str,
                              file_index: int, voucher_index: int) -> list[ParsedSheet]:
    entries: dict[str, list[dict[str, Any]]] = {"voucher_ledger_entries": [], "voucher_inventory_entries": []}
    for child in list(node):
        tag = _local(child.tag)
        if tag not in {"ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST",
                       "ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"}:
            continue
        is_inventory = "INVENTORY" in tag
        bucket = "voucher_inventory_entries" if is_inventory else "voucher_ledger_entries"
        row: dict[str, Any] = {
            "voucher_source_id": voucher_id,
            "voucher_date": _direct_child_text(node, "DATE"),
            "voucher_number": _direct_child_text(node, "VOUCHERNUMBER"),
            "voucher_type": node.attrib.get("VCHTYPE") or _direct_child_text(node, "VOUCHERTYPENAME"),
        }
        row.update(_flatten_object(child))
        entries[bucket].append(row)

    output = []
    for table, rows in entries.items():
        if not rows:
            continue
        headers = sorted({key for row in rows for key in row})
        output.append(ParsedSheet(
            sheet_id=f"f{file_index}_s{voucher_index}_{table}",
            source_file=source_file,
            sheet_name=table,
            headers=headers,
            rows=[[row.get(h) for h in headers] for row in rows],
            header_row_index=0,
        ))
    return output


def parse_tally_xml_bytes(content: bytes, filename: str, *, file_index: int = 0) -> list[ParsedSheet]:
    """Parse native TallyPrime XML exports into one tabular sheet per object type.

    Repeated voucher ledger/inventory entries are also emitted as child tables linked
    to the voucher GUID/MasterID, so line-level amounts are not lost in a wide row.
    """
    if len(content) > _MAX_XML_BYTES:
        raise ValueError(f"Tally XML file '{filename}' exceeds the {_MAX_XML_BYTES // (1024 * 1024)} MB limit.")
    upper = content[: min(len(content), 4096)].upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError(f"XML declarations with DTD/entities are not accepted in '{filename}'.")
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Tally XML in '{filename}': {exc}") from exc

    # Tally response envelope can include STATUS=0 with an error description.
    status = _text(root, "STATUS")
    if status == "0":
        desc = _text(root, "DESC", "LINEERROR") or "Tally reported an unsuccessful export."
        raise ValueError(f"Tally XML export '{filename}' reports failure: {desc}")

    objects: dict[str, list[dict[str, Any]]] = defaultdict(list)
    child_sheets: list[ParsedSheet] = []
    object_index = 0
    for node in root.iter():
        tag = _local(node.tag)
        if tag not in _TALLY_OBJECT_TAGS:
            continue
        flat = _flatten_object(node)
        if not flat:
            continue
        object_id = (
            _direct_child_text(node, "GUID")
            or _direct_child_text(node, "MASTERID")
            or _direct_child_text(node, "ALTERID")
            or _direct_child_text(node, "NAME")
            or f"{tag.lower()}_{len(objects[tag]) + 1}"
        )
        flat["source_object_id"] = object_id
        flat["source_object_type"] = tag.lower()
        objects[tag].append(flat)
        if tag == "VOUCHER":
            child_sheets.extend(_extract_voucher_children(
                node, object_id, filename, file_index, object_index
            ))
        object_index += 1

    parsed: list[ParsedSheet] = []
    for tag, records in objects.items():
        headers = sorted({key for record in records for key in record})
        safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", tag.lower()).strip("_")
        parsed.append(ParsedSheet(
            sheet_id=f"f{file_index}_tally_{safe_name}",
            source_file=filename,
            sheet_name=safe_name,
            headers=headers,
            rows=[[record.get(header) for header in headers] for record in records],
            header_row_index=0,
        ))
    # Merge voucher child rows into one table per child object type per source file.
    grouped_children: dict[str, list[ParsedSheet]] = defaultdict(list)
    for child_sheet in child_sheets:
        grouped_children[child_sheet.sheet_name].append(child_sheet)
    for child_name, parts in grouped_children.items():
        headers = sorted({header for part in parts for header in part.headers})
        rows = []
        for part in parts:
            positions = {header: idx for idx, header in enumerate(part.headers)}
            for row in part.rows:
                rows.append([row[positions[h]] if h in positions else None for h in headers])
        parsed.append(ParsedSheet(
            sheet_id=f"f{file_index}_tally_{child_name}",
            source_file=filename,
            sheet_name=child_name,
            headers=headers,
            rows=rows,
            header_row_index=0,
        ))
    return parsed
