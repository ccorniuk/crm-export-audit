"""Local CSV and JSON loaders with HubSpot/Salesforce dialect detection."""

from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path
from typing import Any

from .models import ExportDataset


HUBSPOT_MARKERS = {
    "record id",
    "lifecycle stage",
    "lead status",
    "associated company",
    "contact owner",
    "deal owner",
    "deal stage",
    "hs_object_id",
    "lifecyclestage",
    "hubspot_owner_id",
    "associated company id",
}

SALESFORCE_MARKERS = {
    "leadid",
    "contactid",
    "accountid",
    "opportunityid",
    "ownerid",
    "isconverted",
    "convertedaccountid",
    "stagename",
    "leadsource",
    "closedate",
    "createddate",
    "account name",
    "lead status",
}


def detect_crm_dialect(headers: list[str], forced: str = "auto") -> str:
    """Identify whether an export came from HubSpot, Salesforce, or a generic CRM."""
    if forced in {"hubspot", "salesforce", "generic"}:
        return forced

    lower_headers = {h.strip().lower() for h in headers if h}
    hs_score = sum(1 for h in lower_headers if h in HUBSPOT_MARKERS or h.startswith("hs_"))
    sf_score = sum(
        1
        for h in lower_headers
        if h in SALESFORCE_MARKERS or h.endswith("__c") or h.endswith("__r")
    )

    if hs_score > sf_score and hs_score >= 1:
        return "hubspot"
    if sf_score > hs_score and sf_score >= 1:
        return "salesforce"
    return "generic"


def _stringify(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False, sort_keys=True)
    return str(val).strip()


def _parse_csv_text(text: str) -> tuple[list[str], list[dict[str, str]]]:
    stream = io.StringIO(text)
    reader = csv.DictReader(stream)
    if reader.fieldnames is None:
        return [], []
    headers = [h.strip() for h in reader.fieldnames if h is not None]
    rows: list[dict[str, str]] = []
    for raw_row in reader:
        cleaned: dict[str, str] = {}
        for key, val in raw_row.items():
            if key is None:
                continue
            cleaned[key.strip()] = _stringify(val)
        if any(v != "" for v in cleaned.values()):
            rows.append(cleaned)
    return headers, rows


def _extract_json_records(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        raw_records = data
    elif isinstance(data, dict):
        for container_key in ("results", "records", "data", "objects", "items", "contacts", "deals"):
            candidate = data.get(container_key)
            if isinstance(candidate, list):
                raw_records = candidate
                break
        else:
            raw_records = [data]
    else:
        raise ValueError("JSON export must be an array of objects or an object containing a records/results array.")

    normalized: list[dict[str, Any]] = []
    for item in raw_records:
        if not isinstance(item, dict):
            continue
        # HubSpot CRM API/export shape: {"id": "123", "properties": {...}}
        if "properties" in item and isinstance(item["properties"], dict):
            flat: dict[str, Any] = {}
            if "id" in item and "hs_object_id" not in item["properties"]:
                flat["id"] = item["id"]
            for k, v in item["properties"].items():
                flat[str(k)] = v
            normalized.append(flat)
        else:
            # Strip Salesforce SOAP/REST metadata block if present
            flat = {str(k): v for k, v in item.items() if k != "attributes"}
            normalized.append(flat)
    return normalized


def _parse_json_text(text: str) -> tuple[list[str], list[dict[str, str]]]:
    data = json.loads(text)
    records = _extract_json_records(data)
    headers: list[str] = []
    seen: set[str] = set()
    for rec in records:
        for key in rec.keys():
            clean_key = key.strip()
            if clean_key not in seen:
                seen.add(clean_key)
                headers.append(clean_key)
    rows: list[dict[str, str]] = []
    for rec in records:
        row = {h: _stringify(rec.get(h, "")) for h in headers}
        if any(v != "" for v in row.values()):
            rows.append(row)
    return headers, rows


def load_export(
    source: str,
    *,
    input_format: str = "auto",
    crm: str = "auto",
) -> ExportDataset:
    """Load a local CSV or JSON export (or stdin when source == '-')."""
    if source == "-":
        text = sys.stdin.read()
        label = "<stdin>"
        fmt = input_format
        if fmt == "auto":
            stripped = text.lstrip()
            fmt = "json" if stripped.startswith(("[", "{")) else "csv"
    else:
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"Export file not found: {path}")
        if not path.is_file():
            raise ValueError(f"Expected a file path, got directory: {path}")
        text = path.read_text(encoding="utf-8-sig")
        label = str(path)
        fmt = input_format
        if fmt == "auto":
            suffix = path.suffix.lower()
            if suffix == ".json":
                fmt = "json"
            elif suffix in {".csv", ".tsv"}:
                fmt = "csv"
            else:
                stripped = text.lstrip()
                fmt = "json" if stripped.startswith(("[", "{")) else "csv"

    if fmt == "json":
        headers, rows = _parse_json_text(text)
    elif fmt == "csv":
        headers, rows = _parse_csv_text(text)
    else:
        raise ValueError(f"Unsupported input format: {fmt}. Use 'csv', 'json', or 'auto'.")

    dialect = detect_crm_dialect(headers, forced=crm)
    return ExportDataset(
        source=label,
        file_format=fmt,
        crm_dialect=dialect,
        headers=headers,
        rows=rows,
    )
