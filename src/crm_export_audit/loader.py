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
    text = str(val)
    # Treat whitespace-only cells as empty, but preserve raw padding on populated values
    # so CA006 whitespace-drift detection works accurately.
    return "" if text.strip() == "" else text


def _decode_bytes(raw: bytes) -> str:
    """Decode CSV/JSON bytes supporting UTF-16 (BOM or BOM-less), UTF-8/BOM, Windows-1252, and Latin-1."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    sample = raw[:512]
    if len(sample) >= 4 and b"\x00" in sample:
        even_nuls = sample[0::2].count(0)
        odd_nuls = sample[1::2].count(0)
        half = len(sample) // 2
        if odd_nuls > half * 0.4 and even_nuls < half * 0.1:
            return raw.decode("utf-16-le")
        if even_nuls > half * 0.4 and odd_nuls < half * 0.1:
            return raw.decode("utf-16-be")
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _detect_delimiter(text: str, suffix: str = "") -> str:
    """Auto-detect delimiter among ',', '\\t', ';', and '|'."""
    if suffix.lower() == ".tsv":
        return "\t"

    lines = [ln for ln in text.splitlines() if ln.strip()][:10]
    if not lines:
        return ","

    candidates = (",", "\t", ";", "|")
    sample = "\n".join(lines)
    sniffer_choice: str | None = None
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        if dialect.delimiter in candidates:
            sniffer_choice = dialect.delimiter
    except csv.Error:
        pass

    # Score candidate delimiters by parsed column count and row-width consistency.
    best_delim: str | None = None
    best_score: tuple[int, int, int, int] = (0, 0, 0, 0)
    for priority_idx, delim in enumerate(candidates):
        try:
            parsed = list(csv.reader(io.StringIO(sample), delimiter=delim))
        except csv.Error:
            continue
        if not parsed:
            continue
        header_cols = len(parsed[0])
        if header_cols < 2:
            continue
        consistent_rows = sum(1 for r in parsed[1:] if len(r) == header_cols)
        sniffer_bonus = 1 if delim == sniffer_choice else 0
        # Prefer consistent multi-column rows, then sniffer match, then column count, then priority.
        score = (consistent_rows, sniffer_bonus, header_cols, -priority_idx)
        if best_delim is None or score > best_score:
            best_delim = delim
            best_score = score

    if best_delim is not None:
        return best_delim
    if sniffer_choice is not None:
        return sniffer_choice
    return ","


def _parse_csv_text(
    text: str,
    *,
    delimiter: str = ",",
) -> tuple[list[str], list[dict[str, str]], list[str], int, str | None]:
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream, delimiter=delimiter)
    try:
        raw_headers = next(reader)
    except StopIteration:
        return [], [], [], 0, None

    empty_header_count = 0
    duplicate_headers: list[str] = []
    seen_counts: dict[str, int] = {}
    headers: list[str] = []
    col_keys: list[str | None] = []

    for h in raw_headers:
        clean = h.strip() if h is not None else ""
        if clean == "":
            empty_header_count += 1
            col_keys.append(None)
            continue
        if clean in seen_counts:
            seen_counts[clean] += 1
            if clean not in duplicate_headers:
                duplicate_headers.append(clean)
            disambig = f"{clean} [dup {seen_counts[clean]}]"
            headers.append(disambig)
            col_keys.append(disambig)
        else:
            seen_counts[clean] = 1
            headers.append(clean)
            col_keys.append(clean)

    raw_header_warning: str | None = None
    if len(headers) == 1 and ("\t" in headers[0] or ";" in headers[0]):
        bad_tok = "tab" if "\t" in headers[0] else "semicolon"
        raw_header_warning = (
            f"Export parsed as a single column whose header still contains unparsed {bad_tok} delimiter(s)."
        )

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        cleaned: dict[str, str] = {}
        has_data = False
        for idx, key in enumerate(col_keys):
            if key is None:
                continue
            val = _stringify(raw_row[idx] if idx < len(raw_row) else "")
            cleaned[key] = val
            if val != "":
                has_data = True
        if has_data:
            rows.append(cleaned)
    return headers, rows, duplicate_headers, empty_header_count, raw_header_warning


def _extract_json_records(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        raw_records = data
    elif isinstance(data, dict):
        for container_key in (
            "results",
            "records",
            "data",
            "objects",
            "items",
            "contacts",
            "deals",
            "leads",
            "accounts",
            "companies",
            "opportunities",
        ):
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


def _parse_json_text(text: str) -> tuple[list[str], list[dict[str, str]], list[str]]:
    data = json.loads(text)
    records = _extract_json_records(data)
    headers: list[str] = []
    seen: set[str] = set()
    duplicate_headers: list[str] = []
    cleaned_records: list[dict[str, Any]] = []

    for rec in records:
        rec_clean: dict[str, Any] = {}
        for key, val in rec.items():
            clean_key = key.strip()
            if clean_key in rec_clean:
                if clean_key not in duplicate_headers:
                    duplicate_headers.append(clean_key)
                # Preserve first non-empty value if stripped keys collide
                if rec_clean[clean_key] in (None, "") and val not in (None, ""):
                    rec_clean[clean_key] = val
            else:
                rec_clean[clean_key] = val
            if clean_key not in seen:
                seen.add(clean_key)
                headers.append(clean_key)
        cleaned_records.append(rec_clean)

    rows: list[dict[str, str]] = []
    for rec_clean in cleaned_records:
        row = {h: _stringify(rec_clean.get(h, "")) for h in headers}
        if any(v != "" for v in row.values()):
            rows.append(row)
    return headers, rows, duplicate_headers


def load_export(
    source: str,
    *,
    input_format: str = "auto",
    crm: str = "auto",
) -> ExportDataset:
    """Load a local CSV or JSON export (or stdin when source == '-')."""
    suffix = ""
    if source == "-":
        text = sys.stdin.read().lstrip("\ufeff")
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
        text = _decode_bytes(path.read_bytes())
        label = str(path)
        suffix = path.suffix.lower()
        fmt = input_format
        if fmt == "auto":
            if suffix == ".json":
                fmt = "json"
            elif suffix in {".csv", ".tsv"}:
                fmt = "csv"
            else:
                stripped = text.lstrip()
                fmt = "json" if stripped.startswith(("[", "{")) else "csv"

    delimiter: str | None = None
    duplicate_headers: list[str] = []
    empty_header_count = 0
    raw_header_warning: str | None = None

    if fmt == "json":
        headers, rows, duplicate_headers = _parse_json_text(text)
    elif fmt == "csv":
        delimiter = _detect_delimiter(text, suffix=suffix)
        headers, rows, duplicate_headers, empty_header_count, raw_header_warning = _parse_csv_text(
            text, delimiter=delimiter
        )
    else:
        raise ValueError(f"Unsupported input format: {fmt}. Use 'csv', 'json', or 'auto'.")

    dialect = detect_crm_dialect(headers, forced=crm)
    return ExportDataset(
        source=label,
        file_format=fmt,
        crm_dialect=dialect,
        headers=headers,
        rows=rows,
        delimiter=delimiter,
        duplicate_headers=duplicate_headers,
        empty_header_count=empty_header_count,
        raw_header_warning=raw_header_warning,
    )
