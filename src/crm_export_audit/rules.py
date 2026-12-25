"""Deterministic CRM hygiene, deduplication, lifecycle, and schema-drift checks."""

from __future__ import annotations

import datetime as dt
import difflib
import math
import re
from collections import Counter, defaultdict
from urllib.parse import urlparse

from .models import (
    AuditConfig,
    ColumnProfile,
    ExportDataset,
    Finding,
    PipelineSummary,
    SchemaDiffResult,
)

EMAIL_RE = re.compile(
    r"^(?!\.)(?!.*\.\.)[A-Za-z0-9._%+'\-]+(?<!\.)@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+"
    r"(?:[A-Za-z]{2,}|xn--[A-Za-z0-9\-]{2,})$",
    re.IGNORECASE,
)
NUM_RE = re.compile(
    r"^\(?\s*[+\-]?\s*[\$\€\£]?\s*[+\-]?\s*(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d+)?\s*\)?$"
)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)
BOOL_VALUES = {"true", "false", "yes", "no", "0", "1", "y", "n"}

# Match dotted/spaced legal suffixes BEFORE stripping punctuation, so S.A., B.V., L.L.C. etc. strip cleanly.
LEGAL_SUFFIX_RE = re.compile(
    r"(?:^|[\s,]+)(?:"
    r"pty\.?\s+ltd\.?|incorporated|corporation|company|limited|sarl|gmbh|corp\.?|inc\.?|llc|l\.l\.c\.?|"
    r"ltd\.?|plc|llp|l\.l\.p\.?|lp|l\.p\.?|pty\.?|s\.a\.s\.?|sas|s\.r\.l\.?|srl|s\.a\.?|sa|"
    r"b\.v\.?|bv|n\.v\.?|nv|a\.g\.?|ag|k\.g\.?|kg|co\.?"
    r")\.?$",
    re.IGNORECASE,
)
TRAILING_CONJ_RE = re.compile(r"[\s,]+(?:&|and)$", re.IGNORECASE)

DATE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("iso", re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$")),
    ("slash", re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?$", re.IGNORECASE)),
    ("dash_dmy", re.compile(r"^\d{1,2}-\d{1,2}-\d{4}$")),
    ("named_month", re.compile(r"^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}$", re.IGNORECASE)),
]

LARGE_BLOCK_THRESHOLD = 250
SUB_BLOCK_CAP = 500

FREEMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "icloud.com",
    "me.com",
    "aol.com",
    "protonmail.com",
    "proton.me",
    "mail.com",
}

ROLE_PREFIXES = {
    "info",
    "sales",
    "support",
    "admin",
    "hello",
    "contact",
    "noreply",
    "no-reply",
    "marketing",
    "billing",
    "help",
    "office",
    "team",
    "hr",
    "careers",
}

DEFAULT_LIFECYCLE_STAGES = {
    "subscriber",
    "lead",
    "marketing qualified lead",
    "marketingqualifiedlead",
    "mql",
    "sales qualified lead",
    "salesqualifiedlead",
    "sql",
    "opportunity",
    "customer",
    "evangelist",
    "other",
    "prospect",
    "qualified",
    "unqualified",
}

STANDARD_CRM_COLUMNS = {
    "id",
    "record id",
    "hs_object_id",
    "first name",
    "firstname",
    "last name",
    "lastname",
    "full name",
    "name",
    "email",
    "email address",
    "phone",
    "phone number",
    "company",
    "company name",
    "associated company",
    "account",
    "account name",
    "accountid",
    "contactid",
    "leadid",
    "opportunityid",
    "owner",
    "ownerid",
    "contact owner",
    "deal owner",
    "account owner",
    "lifecycle stage",
    "lifecyclestage",
    "lead status",
    "leadstatus",
    "lead source",
    "leadsource",
    "deal stage",
    "dealstage",
    "stage",
    "stagename",
    "amount",
    "create date",
    "created date",
    "createdate",
    "createddate",
    "close date",
    "closedate",
    "last activity date",
    "lastactivitydate",
    "last modified date",
    "lastmodifieddate",
    "last contacted",
    "next step",
    "nextstep",
    "domain",
    "website",
    "website url",
    "company domain name",
    "country",
    "state",
    "city",
    "industry",
    "job title",
    "title",
    "isconverted",
    "convertedaccountid",
    "pipeline",
    "deal name",
}

COUNTRY_SYNONYM_GROUPS = [
    {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"},
    {"uk", "u.k.", "united kingdom", "great britain", "gb"},
    {"ca", "can", "canada"},
    {"de", "deu", "germany"},
    {"fr", "fra", "france"},
    {"au", "aus", "australia"},
]


def _norm_header(name: str) -> str:
    return re.sub(r"[\s_\-]+", " ", name.strip().lower())


def _find_column(headers: list[str], candidates: list[str]) -> str | None:
    norm_map = {_norm_header(h): h for h in headers}
    for cand in candidates:
        nc = _norm_header(cand)
        if nc in norm_map:
            return norm_map[nc]
    return None


def _is_custom_column(header: str, dialect: str, config: AuditConfig) -> bool:
    if header in config.custom_fields or header.lower() in {c.lower() for c in config.custom_fields}:
        return True
    lower = header.strip().lower()
    if lower.endswith("__c") or lower.endswith("__r"):
        return True
    if lower.startswith("custom_"):
        return True
    # HubSpot hs_* properties are built-in system fields, not custom fields.
    if dialect == "hubspot" and lower.startswith("hs_"):
        return False
    # Salesforce custom fields carry __c / __r suffixes; others are standard fields.
    if dialect == "salesforce":
        return False
    if _norm_header(header) not in STANDARD_CRM_COLUMNS and lower not in STANDARD_CRM_COLUMNS:
        return True
    return False


_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$")
_SLASH_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?$", re.IGNORECASE)
_DASH_DATE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})-(\d{4})$")
_SEPT_RE = re.compile(r"^Sept\.?\b", re.IGNORECASE)


def _match_date_format(value: str) -> str | None:
    v = value.strip()
    for fmt_name, pattern in DATE_PATTERNS:
        if pattern.match(v):
            return fmt_name
    return None


def _infer_date_order(values: list[str]) -> str:
    """Infer 'dmy', 'mdy', or 'mixed' for slash/dash numeric dates in a column."""
    saw_dmy = False
    saw_mdy = False
    for raw in values:
        v = raw.strip()
        if not v:
            continue
        m = _SLASH_DATE_RE.match(v) or _DASH_DATE_RE.match(v)
        if not m:
            continue
        p1, p2 = int(m.group(1)), int(m.group(2))
        if p1 > 12 and 1 <= p2 <= 12:
            saw_dmy = True
        elif p2 > 12 and 1 <= p1 <= 12:
            saw_mdy = True
        if saw_dmy and saw_mdy:
            return "mixed"
    if saw_dmy:
        return "dmy"
    return "mdy"


def _parse_date(value: str, *, date_order: str = "mdy") -> dt.date | None:
    v = value.strip()
    if not v:
        return None
    m = _ISO_DATE_RE.match(v)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _SLASH_DATE_RE.match(v)
    if m:
        p1, p2, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000
        if p1 > 12 and 1 <= p2 <= 12:
            month, day = p2, p1
        elif p2 > 12 and 1 <= p1 <= 12:
            month, day = p1, p2
        elif date_order == "dmy":
            month, day = p2, p1
        else:
            month, day = p1, p2
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    m = _DASH_DATE_RE.match(v)
    if m:
        p1, p2, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if p1 > 12 and 1 <= p2 <= 12:
            month, day = p2, p1
        elif p2 > 12 and 1 <= p1 <= 12:
            month, day = p1, p2
        elif date_order == "mdy":
            month, day = p1, p2
        else:
            month, day = p2, p1
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    v_norm = _SEPT_RE.sub("Sep", v)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y", "%b. %d, %Y", "%b. %d %Y"):
        try:
            return dt.datetime.strptime(v_norm, fmt).date()
        except ValueError:
            continue
    return None


def _is_valid_email(email: str) -> bool:
    v = email.strip()
    if not v or v.count("@") != 1:
        return False
    local, _, domain = v.partition("@")
    if len(local) > 64 or len(domain) > 253:
        return False
    return EMAIL_RE.match(v) is not None


_CURRENCY_SYM_RE = re.compile(r"[\$\€\£]")


def _parse_number(value: str) -> float | None:
    v = value.strip()
    if not v:
        return None
    negative = False
    if v.startswith("(") and v.endswith(")"):
        negative = True
        v = v[1:-1].strip()

    # Strip leading sign and/or currency symbol in either order (e.g. "-$500", "$-500").
    while True:
        prev = v
        if v.startswith("-"):
            negative = not negative
            v = v[1:].strip()
        elif v.startswith("+"):
            v = v[1:].strip()
        elif v and v[0] in "$€£":
            v = v[1:].strip()
        if v == prev:
            break

    if not v or not re.match(r"^\d[\d.,]*$", v):
        return None

    # Distinguish EU vs US decimal/thousands separators.
    if "," in v and "." in v:
        if v.rfind(",") > v.rfind("."):
            # EU format: 1.250,50
            cleaned = v.replace(".", "").replace(",", ".")
        else:
            # US format: 1,250.50
            cleaned = v.replace(",", "")
    elif "," in v:
        parts = v.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            # EU decimal: 12,50
            cleaned = f"{parts[0]}.{parts[1]}"
        elif all(len(p) == 3 for p in parts[1:]):
            # US thousands: 12,500
            cleaned = v.replace(",", "")
        else:
            return None
    elif "." in v:
        parts = v.split(".")
        if len(parts) > 2:
            if all(len(p) == 3 for p in parts[1:]):
                cleaned = v.replace(".", "")
            else:
                return None
        else:
            cleaned = v
    else:
        cleaned = v

    try:
        num = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    return -num if negative else num


def _normalize_domain(raw: str) -> str:
    val = raw.strip().lower()
    if not val:
        return ""
    if "://" in val:
        host = urlparse(val).netloc
    else:
        host = val.split("/")[0]
    host = host.split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host.strip(".")


def _normalize_company_name(raw: str) -> str:
    """Normalize company names by stripping legal suffixes (including dotted forms), punctuation, and trailing '&'/'and'."""
    val = raw.strip().lower()
    if not val:
        return ""
    # Strip legal suffixes BEFORE removing punctuation so S.A., B.V., L.L.C., Inc., etc. match accurately.
    val = re.sub(r"[\s,]+$", "", val)
    removed_suffix = False
    while True:
        match = LEGAL_SUFFIX_RE.search(val)
        if not match or match.start() == 0:
            break
        candidate = val[: match.start()].strip(" ,.")
        if not candidate:
            break
        removed_suffix = True
        val = candidate
        # If a suffix was removed, strip a dangling '&' or 'and' immediately preceding it.
        if TRAILING_CONJ_RE.search(val):
            conj_stripped = TRAILING_CONJ_RE.sub("", val).strip(" ,.")
            if conj_stripped:
                val = conj_stripped

    val = val.replace("&", " and ")
    val = re.sub(r"[^\w\s]", " ", val)
    val = re.sub(r"\s+", " ", val).strip()
    if removed_suffix:
        while True:
            match = LEGAL_SUFFIX_RE.search(val)
            if not match or match.start() == 0:
                break
            candidate = val[: match.start()].strip()
            if not candidate:
                break
            val = candidate
    return val


def _normalize_email_alias(email: str) -> str:
    local, _, domain = email.lower().partition("@")
    if not domain:
        return email.lower()
    if domain in {"gmail.com", "googlemail.com"}:
        domain = "gmail.com"
        local = local.split("+", 1)[0].replace(".", "")
    else:
        local = local.split("+", 1)[0]
    return f"{local}@{domain}"


def _normalize_stage(stage: str) -> str:
    return re.sub(r"[\s_\-]+", " ", stage.strip().lower())


_CLOSED_STAGE_TOKEN_RE = re.compile(r"\b(?:closed|won|lost|disqualified|churned|cancelled|canceled)\b")


def _is_closed_stage(stage: str) -> bool:
    s = _normalize_stage(stage)
    return _CLOSED_STAGE_TOKEN_RE.search(s) is not None


def _is_closed_won_stage(stage: str) -> bool:
    s = _normalize_stage(stage)
    return s in {"closed won", "closedwon", "won"} or "closed won" in s


def _infer_column_type(values: list[str]) -> str:
    non_empty = [v.strip() for v in values if v.strip() != ""]
    if not non_empty:
        return "empty"
    sample = non_empty[:200]
    n = len(sample)
    if sum(1 for v in sample if _is_valid_email(v)) / n >= 0.8:
        return "email"
    if sum(1 for v in sample if URL_RE.match(v)) / n >= 0.8:
        return "url"
    if sum(1 for v in sample if v.lower() in BOOL_VALUES) / n >= 0.9:
        return "boolean"
    if sum(1 for v in sample if _match_date_format(v) is not None) / n >= 0.8:
        return "date"
    if sum(1 for v in sample if _parse_number(v) is not None) / n >= 0.85:
        return "numeric"
    return "string"


def check_export_structure(dataset: ExportDataset, ignored: set[str] | None = None) -> list[Finding]:
    """Structural checks for empty exports, unparsed delimiters, duplicate/blank headers."""
    ign = ignored or set()
    findings: list[Finding] = []

    if "CA008" not in ign:
        if dataset.raw_header_warning:
            findings.append(
                Finding(
                    rule_id="CA008",
                    severity="WARNING",
                    category="Schema Drift",
                    column=dataset.headers[0] if dataset.headers else None,
                    message=dataset.raw_header_warning,
                    recommendation="Re-export using standard comma, tab, or semicolon delimiters without wrapping the header row in quotes.",
                    affected_count=1,
                    affected_pct=0.0,
                    examples=dataset.headers[:1],
                )
            )
        elif len(dataset.headers) == 1 and ("\t" in dataset.headers[0] or ";" in dataset.headers[0]):
            bad_tok = "tab" if "\t" in dataset.headers[0] else "semicolon"
            findings.append(
                Finding(
                    rule_id="CA008",
                    severity="WARNING",
                    category="Schema Drift",
                    column=dataset.headers[0],
                    message=f"Export parsed as a single column whose header still contains unparsed {bad_tok} delimiter(s).",
                    recommendation="Re-export with proper delimiter formatting before trusting audit scores.",
                    affected_count=1,
                    affected_pct=0.0,
                    examples=dataset.headers[:1],
                )
            )

        if dataset.duplicate_headers:
            findings.append(
                Finding(
                    rule_id="CA008",
                    severity="WARNING",
                    category="Schema Drift",
                    column=", ".join(dataset.duplicate_headers[:5]),
                    message=f"{len(dataset.duplicate_headers)} duplicate header name(s) detected in export.",
                    recommendation="Deduplicate column headers in the CRM report or export view so downstream loaders do not overwrite data.",
                    affected_count=len(dataset.duplicate_headers),
                    affected_pct=0.0,
                    examples=dataset.duplicate_headers[:5],
                )
            )

    if "CA001" not in ign and dataset.empty_header_count > 0:
        findings.append(
            Finding(
                rule_id="CA001",
                severity="WARNING",
                category="Schema Hygiene",
                column=None,
                message=f"{dataset.empty_header_count} empty column header(s) detected (e.g. trailing comma in CSV header).",
                recommendation="Remove trailing commas or unnamed columns from export headers.",
                affected_count=dataset.empty_header_count,
                affected_pct=0.0,
                examples=[],
            )
        )

    if "CA005" not in ign and len(dataset.rows) == 0:
        findings.append(
            Finding(
                rule_id="CA005",
                severity="ERROR",
                category="Completeness",
                column=None,
                message="Export contains 0 data rows; cannot verify CRM hygiene.",
                recommendation="Confirm export filters, date range, and permissions before running an audit.",
                affected_count=0,
                affected_pct=100.0,
                examples=[],
            )
        )

    return findings


def profile_columns(dataset: ExportDataset, config: AuditConfig) -> list[ColumnProfile]:
    """Compute fill rate, cardinality, and inferred type for every column."""
    total = len(dataset.rows)
    profiles: list[ColumnProfile] = []
    for header in dataset.headers:
        vals = [row.get(header, "") for row in dataset.rows]
        non_empty_vals = [v for v in vals if v != ""]
        non_empty = len(non_empty_vals)
        fill_rate = (non_empty / total) if total > 0 else 0.0
        distinct = len(set(non_empty_vals))
        inferred = _infer_column_type(non_empty_vals)
        samples: list[str] = []
        seen_s: set[str] = set()
        for v in non_empty_vals:
            if v not in seen_s:
                seen_s.add(v)
                samples.append(v)
            if len(samples) >= 3:
                break
        profiles.append(
            ColumnProfile(
                name=header,
                non_empty=non_empty,
                total_rows=total,
                fill_rate=fill_rate,
                distinct_count=distinct,
                inferred_type=inferred,
                is_custom=_is_custom_column(header, dataset.crm_dialect, config),
                sample_values=samples,
            )
        )
    return profiles


def check_zombie_fields(
    profiles: list[ColumnProfile],
    config: AuditConfig,
) -> list[Finding]:
    """CA001: Empty columns, low-fill zombie custom fields, and single-value constants."""
    findings: list[Finding] = []
    if not profiles:
        return findings

    empty_cols = [p.name for p in profiles if p.total_rows > 0 and p.non_empty == 0]
    if empty_cols:
        findings.append(
            Finding(
                rule_id="CA001",
                severity="WARNING",
                category="Schema Hygiene",
                column=", ".join(empty_cols[: config.max_examples]),
                message=f"{len(empty_cols)} column(s) are 100% empty across all {profiles[0].total_rows} records.",
                recommendation="Archive or remove unused CRM properties from export views and page layouts.",
                affected_count=len(empty_cols),
                affected_pct=(len(empty_cols) / len(profiles)) * 100,
                examples=empty_cols[: config.max_examples],
            )
        )

    zombies = [
        p
        for p in profiles
        if p.total_rows >= 5
        and p.non_empty > 0
        and p.fill_rate < config.zombie_threshold
        and p.is_custom
    ]
    if zombies:
        examples = [f"{p.name} ({p.fill_rate * 100:.1f}% fill, {p.non_empty}/{p.total_rows})" for p in zombies[: config.max_examples]]
        findings.append(
            Finding(
                rule_id="CA001",
                severity="WARNING",
                category="Schema Hygiene",
                column=", ".join(p.name for p in zombies[: config.max_examples]),
                message=(
                    f"{len(zombies)} zombie custom field(s) have fill rate below "
                    f"{config.zombie_threshold * 100:.0f}%."
                ),
                recommendation="Audit whether these custom fields are still mapped in forms/workflows; deprecate or consolidate.",
                affected_count=len(zombies),
                affected_pct=(len(zombies) / len(profiles)) * 100,
                examples=examples,
            )
        )

    constants = [
        p
        for p in profiles
        if p.total_rows >= 10 and p.non_empty >= 10 and p.distinct_count == 1
    ]
    if constants:
        examples = [f"{p.name} = '{p.sample_values[0]}'" for p in constants[: config.max_examples]]
        findings.append(
            Finding(
                rule_id="CA001",
                severity="INFO",
                category="Schema Hygiene",
                column=", ".join(p.name for p in constants[: config.max_examples]),
                message=f"{len(constants)} column(s) contain only a single constant value across all populated rows.",
                recommendation="Verify whether a broken workflow or default value is overwriting this field.",
                affected_count=len(constants),
                affected_pct=(len(constants) / len(profiles)) * 100,
                examples=examples,
            )
        )

    return findings


_NON_CONTACT_MARKERS = {
    "opportunityid",
    "accountid",
    "stagename",
    "deal stage",
    "dealstage",
    "pipeline",
    "account name",
}


def _name_tokens(full_name_low: str) -> tuple[str, str]:
    parts = [p for p in re.split(r"[\s,]+", full_name_low) if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], parts[-1]


def _fuzzy_compare_members(
    members: list[tuple[int, str, str, str, int]],
    block_label: str,
    threshold: float,
    max_examples: int,
    pair_examples: list[str],
    affected_rows: set[int],
    seen_pairs: set[tuple[int, int]] | None,
) -> int:
    """Compare members sorted by name length using exact length upper bound & cached SequenceMatcher."""
    n = len(members)
    if n < 2:
        return 0
    members_sorted = sorted(members, key=lambda m: m[4])
    scale = (2.0 / threshold) - 1.0 if threshold > 0 else 1e9
    pair_count = 0
    sm = difflib.SequenceMatcher(None, "", "")

    for i in range(n - 1):
        idx_a, raw_a, low_a, em_a, len_a = members_sorted[i]
        max_len_b = int(len_a * scale + 1e-9)
        sm_ready = False
        for j in range(i + 1, n):
            idx_b, raw_b, low_b, em_b, len_b = members_sorted[j]
            if len_b > max_len_b:
                break
            if em_a and em_b and em_a == em_b:
                continue
            if seen_pairs is not None:
                pair_key = (idx_a, idx_b) if idx_a < idx_b else (idx_b, idx_a)
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)

            if low_a == low_b:
                ratio = 1.0
            else:
                if not sm_ready:
                    sm.set_seq2(low_a)
                    sm_ready = True
                sm.set_seq1(low_b)
                if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
                    continue
                ratio = sm.ratio()
                if ratio < threshold:
                    continue

            pair_count += 1
            affected_rows.add(idx_a)
            affected_rows.add(idx_b)
            if len(pair_examples) < max_examples:
                pair_examples.append(
                    f"'{raw_a}' vs '{raw_b}' @ {block_label} ({ratio:.2f})"
                )
    return pair_count


def _fuzzy_scan_blocks(
    blocks: dict[str, list[tuple[int, str, str, str, int]]],
    threshold: float,
    max_examples: int,
    *,
    is_freemail_pool: bool = False,
) -> tuple[int, set[int], list[str], int, set[int]]:
    """Run fuzzy matching across blocks with multi-level sub-blocking for blocks > 250."""
    pair_count = 0
    affected_rows: set[int] = set()
    pair_examples: list[str] = []
    skipped_sub_blocks = 0
    skipped_rows: set[int] = set()

    for block_key, members in blocks.items():
        if len(members) < 2:
            continue
        label = "freemail/no-company" if is_freemail_pool else block_key

        if len(members) <= LARGE_BLOCK_THRESHOLD:
            pair_count += _fuzzy_compare_members(
                members, label, threshold, max_examples, pair_examples, affected_rows, None
            )
            continue

        # Scoped per block so memory stays bounded across large multi-account exports.
        seen_pairs: set[tuple[int, int]] = set()

        # Large block (> 250): sub-block by (last_prefix_2) and (first_prefix_2) so near-dups
        # are caught in near-linear time without quadratic blowup.
        sub_blocks: dict[tuple[str, str], list[tuple[int, str, str, str, int]]] = defaultdict(list)
        for m in members:
            first_tok, last_tok = _name_tokens(m[2])
            if last_tok:
                sub_blocks[("ln2", last_tok[:2])].append(m)
            if first_tok:
                sub_blocks[("fn2", first_tok[:2])].append(m)

        for (kind, _pref), sub_members in sub_blocks.items():
            if len(sub_members) < 2:
                continue
            if len(sub_members) <= SUB_BLOCK_CAP:
                pair_count += _fuzzy_compare_members(
                    sub_members, label, threshold, max_examples, pair_examples, affected_rows, seen_pairs
                )
                continue

            # Level 2 split by full last/first token when a 2-char prefix bucket exceeds cap.
            lvl2: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)
            for m in sub_members:
                first_tok, last_tok = _name_tokens(m[2])
                key = last_tok if kind == "ln2" else first_tok
                lvl2[key].append(m)

            for _k2, sub2 in lvl2.items():
                if len(sub2) < 2:
                    continue
                if len(sub2) <= SUB_BLOCK_CAP:
                    pair_count += _fuzzy_compare_members(
                        sub2, label, threshold, max_examples, pair_examples, affected_rows, seen_pairs
                    )
                else:
                    # Still catch exact normalized full-name duplicates in O(N) before reporting skipped fuzzy comparisons.
                    exact_by_name: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)
                    for m in sub2:
                        exact_by_name[m[2]].append(m)
                    for exact_group in exact_by_name.values():
                        if len(exact_group) > 1:
                            first_em = exact_group[0][3]
                            # Report exact-name match rows without quadratic pair expansion
                            distinct_ems = {m[3] for m in exact_group if m[3]}
                            if len(distinct_ems) > 1 or not first_em:
                                anchor = exact_group[0]
                                for other in exact_group[1:]:
                                    if anchor[3] and other[3] and anchor[3] == other[3]:
                                        continue
                                    pair_key = (anchor[0], other[0]) if anchor[0] < other[0] else (other[0], anchor[0])
                                    if pair_key not in seen_pairs:
                                        seen_pairs.add(pair_key)
                                        pair_count += 1
                                        affected_rows.add(anchor[0])
                                        affected_rows.add(other[0])
                                        if len(pair_examples) < max_examples:
                                            pair_examples.append(
                                                f"'{anchor[1]}' vs '{other[1]}' @ {label} (1.00)"
                                            )
                    skipped_sub_blocks += 1
                    for m in sub2:
                        skipped_rows.add(m[0])

    return pair_count, affected_rows, pair_examples, skipped_sub_blocks, skipped_rows


def check_duplicates(dataset: ExportDataset, config: AuditConfig) -> list[Finding]:
    """CA002: Exact duplicate emails, alias duplicates, duplicate company domains/names, and fuzzy contacts."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    email_col = _find_column(dataset.headers, ["Email", "Email Address", "Work Email"])
    first_col = _find_column(dataset.headers, ["First Name", "FirstName"])
    last_col = _find_column(dataset.headers, ["Last Name", "LastName"])
    name_col = _find_column(dataset.headers, ["Full Name", "Contact Name", "Name"])
    phone_col = _find_column(dataset.headers, ["Phone", "Phone Number", "Mobile", "Mobile Phone"])
    company_col = _find_column(
        dataset.headers,
        ["Company", "Company Name", "Associated Company", "Account Name", "Account"],
    )
    domain_col = _find_column(dataset.headers, ["Company Domain Name", "Domain", "Website", "Website URL"])

    # 1. Exact duplicate emails
    if email_col:
        by_email: dict[str, list[int]] = defaultdict(list)
        for idx, row in enumerate(dataset.rows):
            em = row.get(email_col, "").strip().lower()
            if em:
                by_email[em].append(idx)
        dup_groups = {k: v for k, v in by_email.items() if len(v) > 1}
        if dup_groups:
            dup_rows = sum(len(v) - 1 for v in dup_groups.values())
            examples = [f"{em} ({len(idxs)} rows)" for em, idxs in list(dup_groups.items())[: config.max_examples]]
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="ERROR",
                    category="Deduplication",
                    column=email_col,
                    message=f"{len(dup_groups)} exact duplicate email(s) affecting {dup_rows} extra row(s).",
                    recommendation="Merge duplicate contact records using email as the primary deduplication key.",
                    affected_count=dup_rows,
                    affected_pct=(dup_rows / total) * 100,
                    examples=examples,
                )
            )

        # 2. Alias duplicate emails (e.g. Gmail dot/plus addressing)
        by_alias: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        for idx, row in enumerate(dataset.rows):
            em = row.get(email_col, "").strip().lower()
            if em and "@" in em:
                by_alias[_normalize_email_alias(em)][em].append(idx)
        alias_dups = {k: sorted(v.keys()) for k, v in by_alias.items() if len(v) > 1}
        if alias_dups:
            alias_rows: set[int] = set()
            for alias_key in alias_dups:
                for idxs in by_alias[alias_key].values():
                    alias_rows.update(idxs)
            examples = [" <-> ".join(vals[:3]) for vals in list(alias_dups.values())[: config.max_examples]]
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=email_col,
                    message=f"{len(alias_dups)} email alias duplicate group(s) (dot or +tag variants).",
                    recommendation="Normalize +tag and Gmail dot variants before merging leads.",
                    affected_count=len(alias_rows),
                    affected_pct=min(100.0, (len(alias_rows) / total) * 100),
                    examples=examples,
                )
            )

    # 3. Fuzzy duplicate contacts (skip Opportunity/Account generic "Name" columns)
    norm_headers = {_norm_header(h) for h in dataset.headers}
    use_first_last = bool(first_col and last_col)
    is_non_contact_name_col = (
        not use_first_last
        and name_col is not None
        and _norm_header(name_col) == "name"
        and (not email_col or bool(norm_headers & _NON_CONTACT_MARKERS))
    )
    if (use_first_last or name_col) and not is_non_contact_name_col:
        used_name_col = f"{first_col} + {last_col}" if use_first_last else (name_col or "")
        blocks: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)
        freemail_blocks: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)

        for idx, row in enumerate(dataset.rows):
            if use_first_last:
                f_val = row.get(first_col or "", "").strip()
                l_val = row.get(last_col or "", "").strip()
                full = f"{f_val} {l_val}".strip()
            else:
                full = row.get(name_col or "", "").strip()
                f_val, l_val = _name_tokens(full)
            if len(full) < 4:
                continue
            low = re.sub(r"\s+", " ", full.lower())
            em = row.get(email_col, "").strip().lower() if email_col else ""

            email_dom = em.split("@", 1)[1].strip() if (em and "@" in em) else ""
            col_dom = _normalize_domain(row.get(domain_col, "")) if domain_col else ""
            if email_dom and email_dom not in FREEMAIL_DOMAINS:
                dom = email_dom
            elif col_dom and col_dom not in FREEMAIL_DOMAINS:
                dom = col_dom
            else:
                dom = ""

            comp_norm = _normalize_company_name(row.get(company_col, "")) if company_col else ""
            block_key = dom or comp_norm
            member = (idx, full, low, em, len(low))

            if block_key:
                blocks[block_key].append(member)
            else:
                # Freemail / empty-domain contact with no company: route into freemail-person pool
                last_low = l_val.lower().strip()
                first_low = f_val.lower().strip()
                phone_digits = re.sub(r"\D+", "", row.get(phone_col, "")) if phone_col else ""
                if len(last_low) >= 3:
                    freemail_blocks[f"ln:{last_low}"].append(member)
                elif len(phone_digits) >= 7:
                    freemail_blocks[f"ph:{phone_digits}"].append(member)
                elif len(first_low) >= 3:
                    freemail_blocks[f"fn:{first_low}"].append(member)

        (
            fuzzy_count,
            fuzzy_rows,
            fuzzy_pairs,
            skipped_subs,
            skipped_rows,
        ) = _fuzzy_scan_blocks(blocks, config.fuzzy_threshold, config.max_examples)

        if fuzzy_count > 0:
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=used_name_col,
                    message=(
                        f"{fuzzy_count} likely fuzzy duplicate contact pair(s) within the same company/domain "
                        f"affecting {len(fuzzy_rows)} row(s)."
                    ),
                    recommendation="Review fuzzy pairs before bulk-merging; preserve primary email and activity history.",
                    affected_count=len(fuzzy_rows),
                    affected_pct=min(100.0, (len(fuzzy_rows) / total) * 100),
                    examples=fuzzy_pairs,
                )
            )

        if freemail_blocks:
            fm_threshold = max(config.fuzzy_threshold, 0.88)
            (
                fm_count,
                fm_rows,
                fm_pairs,
                fm_skipped_subs,
                fm_skipped_rows,
            ) = _fuzzy_scan_blocks(
                freemail_blocks,
                fm_threshold,
                config.max_examples,
                is_freemail_pool=True,
            )
            skipped_subs += fm_skipped_subs
            skipped_rows.update(fm_skipped_rows)
            if fm_count > 0:
                findings.append(
                    Finding(
                        rule_id="CA002",
                        severity="WARNING",
                        category="Deduplication",
                        column=used_name_col,
                        message=(
                            f"{fm_count} likely fuzzy duplicate freemail/no-company contact pair(s) "
                            f"affecting {len(fm_rows)} row(s)."
                        ),
                        recommendation="Review matching freemail contacts without company values for duplicate sign-ups before outreach.",
                        affected_count=len(fm_rows),
                        affected_pct=min(100.0, (len(fm_rows) / total) * 100),
                        examples=fm_pairs,
                    )
                )

        if skipped_subs > 0:
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="INFO",
                    category="Deduplication",
                    column=used_name_col,
                    message=(
                        f"Fuzzy deduplication skipped {len(skipped_rows)} contact(s) across "
                        f"{skipped_subs} oversized sub-block(s) exceeding safety cap ({SUB_BLOCK_CAP})."
                    ),
                    recommendation="Split oversized identical-name clusters or export by segment for exhaustive fuzzy matching.",
                    affected_count=len(skipped_rows),
                    affected_pct=min(100.0, (len(skipped_rows) / total) * 100),
                    examples=[],
                )
            )

    # 4. Duplicate company domains mapped to multiple company names
    if domain_col and company_col:
        dom_to_companies: dict[str, set[str]] = defaultdict(set)
        dom_to_rows: dict[str, set[int]] = defaultdict(set)
        for idx, row in enumerate(dataset.rows):
            dom = _normalize_domain(row.get(domain_col, ""))
            comp = row.get(company_col, "").strip()
            if dom and dom not in FREEMAIL_DOMAINS and comp:
                dom_to_companies[dom].add(comp)
                dom_to_rows[dom].add(idx)
        multi_name_domains = {d: sorted(cs) for d, cs in dom_to_companies.items() if len(cs) > 1}
        if multi_name_domains:
            affected_rows: set[int] = set()
            for d in multi_name_domains:
                affected_rows.update(dom_to_rows[d])
            examples = [
                f"{dom} -> {', '.join(names[:3])}"
                for dom, names in list(multi_name_domains.items())[: config.max_examples]
            ]
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=domain_col,
                    message=f"{len(multi_name_domains)} company domain(s) map to multiple inconsistent company names.",
                    recommendation="Standardize company naming and merge duplicate Account/Company records by root domain.",
                    affected_count=len(affected_rows),
                    affected_pct=min(100.0, (len(affected_rows) / total) * 100),
                    examples=examples,
                )
            )

    # 5. Normalized company name variants (legal suffixes Inc/LLC/Corp/S.A./B.V./AG, &, ALL-CAPS)
    if company_col:
        norm_to_raw: dict[str, set[str]] = defaultdict(set)
        norm_to_rows: dict[str, set[int]] = defaultdict(set)
        for idx, row in enumerate(dataset.rows):
            raw_c = row.get(company_col, "").strip()
            if not raw_c:
                continue
            norm_c = _normalize_company_name(raw_c)
            if norm_c:
                norm_to_raw[norm_c].add(raw_c)
                norm_to_rows[norm_c].add(idx)
        suffix_dups = {k: sorted(v) for k, v in norm_to_raw.items() if len(v) > 1}
        if suffix_dups:
            affected_rows = set()
            for norm_c in suffix_dups:
                affected_rows.update(norm_to_rows[norm_c])
            examples = [
                " / ".join(f"'{name}'" for name in names[:3])
                for names in list(suffix_dups.values())[: config.max_examples]
            ]
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=company_col,
                    message=f"{len(suffix_dups)} company name variant group(s) differ only by legal suffix, punctuation, or casing.",
                    recommendation="Normalize legal suffixes (Inc, LLC, Corp) and ALL-CAPS spellings so account roll-ups stay unified.",
                    affected_count=len(affected_rows),
                    affected_pct=min(100.0, (len(affected_rows) / total) * 100),
                    examples=examples,
                )
            )

    return findings


def check_email_hygiene(dataset: ExportDataset, config: AuditConfig) -> list[Finding]:
    """CA003: Invalid email syntax, role-based inboxes, and personal freemail domains."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    email_col = _find_column(dataset.headers, ["Email", "Email Address", "Work Email"])
    if not email_col:
        return findings

    invalid: list[str] = []
    role_based: list[str] = []
    freemail: list[str] = []

    for row in dataset.rows:
        em = row.get(email_col, "").strip()
        if not em:
            continue
        if not _is_valid_email(em):
            invalid.append(em)
            continue
        local, _, domain = em.lower().partition("@")
        if config.flag_role_emails and local in ROLE_PREFIXES:
            role_based.append(em)
        if config.flag_freemail and domain in FREEMAIL_DOMAINS:
            freemail.append(em)

    if invalid:
        findings.append(
            Finding(
                rule_id="CA003",
                severity="ERROR",
                category="Contact Hygiene",
                column=email_col,
                message=f"{len(invalid)} malformed email address(es) will bounce or break enrichment.",
                recommendation="Quarantine or fix malformed emails before syncing to email automation tools.",
                affected_count=len(invalid),
                affected_pct=(len(invalid) / total) * 100,
                examples=invalid[: config.max_examples],
            )
        )

    if role_based:
        findings.append(
            Finding(
                rule_id="CA003",
                severity="WARNING",
                category="Contact Hygiene",
                column=email_col,
                message=f"{len(role_based)} role-based inbox(es) (e.g. info@, sales@, admin@) detected.",
                recommendation="Exclude role-based addresses from outbound nurture sequences to protect sender reputation.",
                affected_count=len(role_based),
                affected_pct=(len(role_based) / total) * 100,
                examples=role_based[: config.max_examples],
            )
        )

    if freemail:
        findings.append(
            Finding(
                rule_id="CA003",
                severity="INFO",
                category="Contact Hygiene",
                column=email_col,
                message=f"{len(freemail)} personal freemail address(es) (gmail, yahoo, etc.) in export.",
                recommendation="Review whether B2B lead routing and domain-based enrichment should filter freemail leads.",
                affected_count=len(freemail),
                affected_pct=(len(freemail) / total) * 100,
                examples=freemail[: config.max_examples],
            )
        )

    return findings


def check_lifecycle_and_pipeline(
    dataset: ExportDataset,
    config: AuditConfig,
    *,
    today: dt.date | None = None,
) -> tuple[list[Finding], PipelineSummary | None]:
    """CA004: Lifecycle stage validity, Closed Won sanity, past-due/stale deals, missing Next Step, and pipeline-at-risk."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings, None

    today_date = today or dt.date.today()

    lifecycle_col = _find_column(dataset.headers, ["Lifecycle Stage", "lifecyclestage"])
    lead_status_col = _find_column(dataset.headers, ["Lead Status", "leadstatus"])
    deal_stage_col = _find_column(dataset.headers, ["Deal Stage", "dealstage", "StageName", "Stage"])
    amount_col = _find_column(dataset.headers, ["Amount", "Deal Amount", "ARR", "Value"])
    close_date_col = _find_column(dataset.headers, ["Close Date", "closedate", "CloseDate"])
    activity_col = _find_column(
        dataset.headers,
        ["Last Activity Date", "LastActivityDate", "Last Contacted", "Last Modified Date", "LastModifiedDate"],
    )
    next_step_col = _find_column(dataset.headers, ["Next Step", "NextStep", "Next Action"])
    company_col = _find_column(
        dataset.headers,
        ["Company", "Company Name", "Associated Company", "Account Name", "Account"],
    )
    is_converted_col = _find_column(dataset.headers, ["IsConverted"])
    conv_acct_col = _find_column(dataset.headers, ["ConvertedAccountId"])
    id_col = _find_column(dataset.headers, ["Record ID", "ID", "hs_object_id", "Deal Name", "Email"])

    def _row_ref(idx: int, row: dict[str, str]) -> str:
        if id_col and row.get(id_col):
            return f"row {idx + 2} ({row[id_col]})"
        return f"row {idx + 2}"

    # 1. Unmapped lifecycle stages
    if lifecycle_col:
        allowed_lc = (
            {s.strip().lower() for s in config.allowed_lifecycle_stages}
            if config.allowed_lifecycle_stages
            else DEFAULT_LIFECYCLE_STAGES
        )
        unknown_lc: Counter[str] = Counter()
        for row in dataset.rows:
            val = row.get(lifecycle_col, "").strip()
            if val and val.lower() not in allowed_lc:
                unknown_lc[val] += 1
        if unknown_lc:
            affected = sum(unknown_lc.values())
            examples = [f"'{k}' ({v} rows)" for k, v in unknown_lc.most_common(config.max_examples)]
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=lifecycle_col,
                    message=f"{affected} record(s) use unmapped lifecycle stage value(s).",
                    recommendation="Map non-standard lifecycle values back to your canonical funnel stages.",
                    affected_count=affected,
                    affected_pct=(affected / total) * 100,
                    examples=examples,
                )
            )

    # 2. Unmapped deal stages (when explicitly configured)
    if deal_stage_col and config.allowed_deal_stages:
        allowed_ds = {s.strip().lower() for s in config.allowed_deal_stages}
        unknown_ds: Counter[str] = Counter()
        for row in dataset.rows:
            val = row.get(deal_stage_col, "").strip()
            if val and val.lower() not in allowed_ds:
                unknown_ds[val] += 1
        if unknown_ds:
            affected = sum(unknown_ds.values())
            examples = [f"'{k}' ({v} rows)" for k, v in unknown_ds.most_common(config.max_examples)]
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=deal_stage_col,
                    message=f"{affected} deal(s) use unmapped pipeline stage value(s).",
                    recommendation="Reconcile legacy or misspelled stage names against your active sales pipeline.",
                    affected_count=affected,
                    affected_pct=(affected / total) * 100,
                    examples=examples,
                )
            )

    # 3. Closed Won with missing or <= 0 Amount
    if deal_stage_col and amount_col:
        zero_won: list[str] = []
        for idx, row in enumerate(dataset.rows):
            stage = row.get(deal_stage_col, "").strip()
            if _is_closed_won_stage(stage):
                amt = _parse_number(row.get(amount_col, ""))
                if amt is None or amt <= 0:
                    zero_won.append(_row_ref(idx, row))
        if zero_won:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="ERROR",
                    category="Lifecycle & Pipeline",
                    column=amount_col,
                    message=f"{len(zero_won)} Closed Won record(s) have a missing or <= 0 {amount_col}.",
                    recommendation="Require a positive Amount on Closed Won deals so revenue attribution and ARR reports stay accurate.",
                    affected_count=len(zero_won),
                    affected_pct=(len(zero_won) / total) * 100,
                    examples=zero_won[: config.max_examples],
                )
            )

    # 4. Open deal pipeline health: past-due close dates, stale activity, missing Next Step, and PipelineSummary
    pipeline_summary: PipelineSummary | None = None
    if deal_stage_col:
        past_due: list[str] = []
        stale_list: list[str] = []
        no_next_step: list[str] = []

        open_deals = 0
        open_value = 0.0
        at_risk_indices: set[int] = set()
        at_risk_value = 0.0
        stage_counts: Counter[str] = Counter()
        stage_values: defaultdict[str, float] = defaultdict(float)

        close_date_order = (
            _infer_date_order([r.get(close_date_col, "") for r in dataset.rows])
            if close_date_col
            else "mdy"
        )
        activity_date_order = (
            _infer_date_order([r.get(activity_col, "") for r in dataset.rows])
            if activity_col
            else "mdy"
        )

        for idx, row in enumerate(dataset.rows):
            stage_raw = row.get(deal_stage_col, "").strip()
            if not stage_raw or _is_closed_stage(stage_raw):
                continue

            open_deals += 1
            amt = _parse_number(row.get(amount_col, "")) if amount_col else None
            deal_val = amt if (amt is not None and amt > 0) else 0.0
            open_value += deal_val
            stage_counts[stage_raw] += 1
            stage_values[stage_raw] += deal_val

            row_at_risk = False
            if close_date_col:
                cdate = _parse_date(row.get(close_date_col, ""), date_order=close_date_order)
                if cdate is not None and cdate < today_date:
                    past_due.append(f"{_row_ref(idx, row)} (Close Date {cdate.isoformat()})")
                    row_at_risk = True

            if activity_col:
                adate = _parse_date(row.get(activity_col, ""), date_order=activity_date_order)
                if adate is not None and (today_date - adate).days > config.stale_open_days:
                    age_days = (today_date - adate).days
                    stale_list.append(f"{_row_ref(idx, row)} ({age_days}d since activity)")
                    row_at_risk = True

            if next_step_col and not row.get(next_step_col, "").strip():
                no_next_step.append(_row_ref(idx, row))
                row_at_risk = True

            if row_at_risk:
                at_risk_indices.add(idx)
                at_risk_value += deal_val

        if past_due:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=close_date_col,
                    message=f"{len(past_due)} open deal(s) have a Close Date in the past.",
                    recommendation="Review overdue pipeline opportunities with sales owners and update close dates or close-lost stale deals.",
                    affected_count=len(past_due),
                    affected_pct=(len(past_due) / total) * 100,
                    examples=past_due[: config.max_examples],
                )
            )

        if stale_list:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=activity_col,
                    message=f"{len(stale_list)} open deal(s) have had no logged activity for > {config.stale_open_days} days.",
                    recommendation="Audit stale deals in weekly pipeline review; re-engage or mark Closed Lost to keep forecasts honest.",
                    affected_count=len(stale_list),
                    affected_pct=(len(stale_list) / total) * 100,
                    examples=stale_list[: config.max_examples],
                )
            )

        if no_next_step:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=next_step_col,
                    message=f"{len(no_next_step)} open deal(s) are missing a documented {next_step_col}.",
                    recommendation="Require a concrete Next Step on all active opportunities before forecasting commit.",
                    affected_count=len(no_next_step),
                    affected_pct=(len(no_next_step) / total) * 100,
                    examples=no_next_step[: config.max_examples],
                )
            )

        if open_deals > 0:
            by_stage = [
                {
                    "stage": stg,
                    "deals": stage_counts[stg],
                    "value": round(stage_values[stg], 2),
                }
                for stg in sorted(stage_counts, key=lambda s: (-stage_values[s], s))
            ]
            pipeline_summary = PipelineSummary(
                open_deals=open_deals,
                open_pipeline_value=open_value,
                at_risk_deals=len(at_risk_indices),
                at_risk_value=at_risk_value,
                past_due_deals=len(past_due),
                stale_deals=len(stale_list),
                missing_next_step_deals=len(no_next_step),
                by_stage=by_stage,
            )

    # 5. Lifecycle vs Lead Status contradictions
    if lifecycle_col and lead_status_col:
        contradictions: list[str] = []
        for idx, row in enumerate(dataset.rows):
            lc = row.get(lifecycle_col, "").strip().lower()
            ls = row.get(lead_status_col, "").strip().lower()
            if lc == "customer" and ls in {"new", "open", "unqualified", "bad timing", "attempted to contact"}:
                contradictions.append(f"{_row_ref(idx, row)} ({row[lifecycle_col]} / {row[lead_status_col]})")
        if contradictions:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=f"{lifecycle_col} / {lead_status_col}",
                    message=f"{len(contradictions)} Customer record(s) still carry an early/unqualified Lead Status.",
                    recommendation="Add a workflow rule that clears or advances Lead Status when Lifecycle Stage reaches Customer.",
                    affected_count=len(contradictions),
                    affected_pct=(len(contradictions) / total) * 100,
                    examples=contradictions[: config.max_examples],
                )
            )

    # 6. Customers missing Company/Account association
    if lifecycle_col and company_col:
        orphan_customers: list[str] = []
        for idx, row in enumerate(dataset.rows):
            if row.get(lifecycle_col, "").strip().lower() == "customer" and not row.get(company_col, "").strip():
                orphan_customers.append(_row_ref(idx, row))
        if orphan_customers:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="WARNING",
                    category="Lifecycle & Pipeline",
                    column=company_col,
                    message=f"{len(orphan_customers)} Customer contact(s) have no associated {company_col}.",
                    recommendation="Associate orphaned customer contacts to their parent Account/Company for renewal and expansion reporting.",
                    affected_count=len(orphan_customers),
                    affected_pct=(len(orphan_customers) / total) * 100,
                    examples=orphan_customers[: config.max_examples],
                )
            )

    # 7. Salesforce converted leads missing ConvertedAccountId
    if is_converted_col and conv_acct_col:
        broken_conv: list[str] = []
        for idx, row in enumerate(dataset.rows):
            if row.get(is_converted_col, "").strip().lower() in {"true", "1", "yes"} and not row.get(conv_acct_col, "").strip():
                broken_conv.append(_row_ref(idx, row))
        if broken_conv:
            findings.append(
                Finding(
                    rule_id="CA004",
                    severity="ERROR",
                    category="Lifecycle & Pipeline",
                    column=conv_acct_col,
                    message=f"{len(broken_conv)} converted Salesforce Lead(s) are missing {conv_acct_col}.",
                    recommendation="Audit lead conversion mapping so converted leads link cleanly to Account records.",
                    affected_count=len(broken_conv),
                    affected_pct=(len(broken_conv) / total) * 100,
                    examples=broken_conv[: config.max_examples],
                )
            )

    return findings, pipeline_summary


def check_completeness(
    dataset: ExportDataset,
    profiles: list[ColumnProfile],
    config: AuditConfig,
) -> list[Finding]:
    """CA005: Missing required core fields and unassigned owners."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    profile_map = {p.name: p for p in profiles}
    core_candidates = config.required_fields or [
        "Email",
        "Email Address",
        "Lifecycle Stage",
        "lifecyclestage",
        "Lead Source",
        "LeadSource",
        "Contact Owner",
        "Deal Owner",
        "Owner",
        "OwnerId",
        "Company",
        "Associated Company",
        "Account Name",
    ]

    checked: set[str] = set()
    has_explicit_required = bool(config.required_fields)
    for cand in core_candidates:
        col = _find_column(dataset.headers, [cand])
        if not col:
            if has_explicit_required:
                findings.append(
                    Finding(
                        rule_id="CA005",
                        severity="WARNING",
                        category="Completeness",
                        column=cand,
                        message=f"Configured required field '{cand}' is missing from export headers.",
                        recommendation=f"Include '{cand}' in the export view or update required_fields in your config.",
                        affected_count=total,
                        affected_pct=100.0,
                        examples=[],
                    )
                )
            continue
        if col in checked:
            continue
        checked.add(col)
        prof = profile_map.get(col)
        if not prof:
            continue
        if prof.fill_rate < config.required_fill_threshold:
            missing = total - prof.non_empty
            findings.append(
                Finding(
                    rule_id="CA005",
                    severity="WARNING",
                    category="Completeness",
                    column=col,
                    message=(
                        f"Core field '{col}' is only {prof.fill_rate * 100:.1f}% populated "
                        f"({missing}/{total} missing; target >= {config.required_fill_threshold * 100:.0f}%)."
                    ),
                    recommendation=f"Make '{col}' required on intake forms or backfill via enrichment/routing rules.",
                    affected_count=missing,
                    affected_pct=(missing / total) * 100,
                    examples=[],
                )
            )

    return findings


def check_picklist_drift(dataset: ExportDataset, config: AuditConfig) -> list[Finding]:
    """CA006: Casing, whitespace, and country synonym drift in categorical fields."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    default_picklists = [
        "Lifecycle Stage",
        "lifecyclestage",
        "Lead Status",
        "leadstatus",
        "Lead Source",
        "LeadSource",
        "Deal Stage",
        "StageName",
        "Country",
        "Industry",
        "Region",
    ]
    target_names = config.picklist_columns or default_picklists
    checked: set[str] = set()

    for name in target_names:
        col = _find_column(dataset.headers, [name])
        if not col or col in checked:
            continue
        checked.add(col)

        raw_counts: Counter[str] = Counter()
        canonical_map: dict[str, set[str]] = defaultdict(set)
        for row in dataset.rows:
            val = row.get(col, "")
            if not val:
                continue
            raw_counts[val] += 1
            canon = re.sub(r"\s+", " ", val.strip().lower())
            canonical_map[canon].add(val)

        variant_groups = [sorted(vs) for vs in canonical_map.values() if len(vs) > 1]
        if variant_groups:
            affected = sum(sum(raw_counts[v] for v in grp) for grp in variant_groups)
            examples = [" / ".join(f"'{v}'" for v in grp[:3]) for grp in variant_groups[: config.max_examples]]
            findings.append(
                Finding(
                    rule_id="CA006",
                    severity="WARNING",
                    category="Standardization",
                    column=col,
                    message=f"Picklist '{col}' has {len(variant_groups)} casing/whitespace drift group(s).",
                    recommendation=f"Normalize '{col}' to a locked dropdown picklist so attribution and funnel reports do not split.",
                    affected_count=affected,
                    affected_pct=(affected / total) * 100,
                    examples=examples,
                )
            )

        if "country" in col.lower():
            lower_to_raw: dict[str, set[str]] = defaultdict(set)
            lower_to_rows: dict[str, set[int]] = defaultdict(set)
            for idx, row in enumerate(dataset.rows):
                val = row.get(col, "")
                if not val:
                    continue
                key = val.strip().lower()
                lower_to_raw[key].add(val)
                lower_to_rows[key].add(idx)
            synonym_hits: list[str] = []
            synonym_rows: set[int] = set()
            for group in COUNTRY_SYNONYM_GROUPS:
                present_keys = [key for key in group if key in lower_to_raw]
                # Count distinct canonical keys so casing-only drift ('US' vs 'us') is not double-flagged.
                if len(present_keys) > 1:
                    present_raw = [raw for key in present_keys for raw in sorted(lower_to_raw[key])]
                    synonym_hits.append(" / ".join(f"'{p}'" for p in sorted(set(present_raw))[:4]))
                    for key in present_keys:
                        synonym_rows.update(lower_to_rows[key])
            if synonym_hits:
                findings.append(
                    Finding(
                        rule_id="CA006",
                        severity="WARNING",
                        category="Standardization",
                        column=col,
                        message=f"Country column '{col}' mixes synonym formats ({len(synonym_hits)} group(s)).",
                        recommendation="Standardize Country values to ISO-3166 alpha-2 codes or a single canonical country list.",
                        affected_count=len(synonym_rows),
                        affected_pct=min(100.0, (len(synonym_rows) / total) * 100),
                        examples=synonym_hits[: config.max_examples],
                    )
                )

    return findings


def check_dates_and_currency(dataset: ExportDataset, config: AuditConfig) -> list[Finding]:
    """CA007: Mixed date formats, impossible calendar dates, impossible date ordering, and mixed currency formats."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    for header in dataset.headers:
        if not any(tok in header.lower() for tok in ("date", "created", "updated", "closed", "contacted")):
            continue
        col_vals = [row.get(header, "").strip() for row in dataset.rows]
        date_order = _infer_date_order(col_vals)
        fmt_counts: Counter[str] = Counter()
        invalid_dates: list[str] = []
        for idx, val in enumerate(col_vals):
            if not val:
                continue
            fmt = _match_date_format(val)
            if fmt:
                fmt_counts[fmt] += 1
                if _parse_date(val, date_order=date_order) is None:
                    invalid_dates.append(f"row {idx + 2} ({val})")
        if len(fmt_counts) > 1 or date_order == "mixed":
            examples = [f"{k}: {v} rows" for k, v in fmt_counts.most_common()]
            if date_order == "mixed":
                examples.append("mixed DMY/MDY order")
            fmt_count = max(len(fmt_counts), 2 if date_order == "mixed" else len(fmt_counts))
            affected = sum(fmt_counts.values())
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="WARNING",
                    category="Data Types & Dates",
                    column=header,
                    message=f"Date column '{header}' mixes {fmt_count} different date formats.",
                    recommendation="Standardize exported dates to ISO-8601 (YYYY-MM-DD) before warehouse or BI ingestion.",
                    affected_count=affected,
                    affected_pct=min(100.0, (affected / total) * 100),
                    examples=examples[: config.max_examples],
                )
            )
        if invalid_dates:
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="ERROR",
                    category="Data Types & Dates",
                    column=header,
                    message=f"{len(invalid_dates)} impossible calendar date(s) found in '{header}'.",
                    recommendation="Correct invalid calendar dates (e.g. Feb 30 or month 13) before syncing to BI or reporting.",
                    affected_count=len(invalid_dates),
                    affected_pct=min(100.0, (len(invalid_dates) / total) * 100),
                    examples=invalid_dates[: config.max_examples],
                )
            )

    create_col = _find_column(dataset.headers, ["Create Date", "Created Date", "createdate", "CreatedDate"])
    close_col = _find_column(dataset.headers, ["Close Date", "closedate", "CloseDate"])
    if create_col and close_col:
        create_order = _infer_date_order([r.get(create_col, "") for r in dataset.rows])
        close_order = _infer_date_order([r.get(close_col, "") for r in dataset.rows])
        impossible: list[str] = []
        for idx, row in enumerate(dataset.rows):
            c_dt = _parse_date(row.get(create_col, ""), date_order=create_order)
            cl_dt = _parse_date(row.get(close_col, ""), date_order=close_order)
            if c_dt and cl_dt and cl_dt < c_dt:
                impossible.append(f"row {idx + 2} (create {c_dt.isoformat()} > close {cl_dt.isoformat()})")
        if impossible:
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="ERROR",
                    category="Data Types & Dates",
                    column=f"{create_col} / {close_col}",
                    message=f"{len(impossible)} record(s) have a Close Date earlier than their Create Date.",
                    recommendation="Fix backdated Close Dates or import timestamps so sales cycle duration metrics stay valid.",
                    affected_count=len(impossible),
                    affected_pct=(len(impossible) / total) * 100,
                    examples=impossible[: config.max_examples],
                )
            )

    amount_col = _find_column(dataset.headers, ["Amount", "Deal Amount", "ARR", "MRR"])
    if amount_col:
        with_symbol = 0
        plain_num = 0
        non_num: list[str] = []
        for row in dataset.rows:
            val = row.get(amount_col, "").strip()
            if not val:
                continue
            parsed = _parse_number(val)
            if parsed is None:
                non_num.append(val)
            elif _CURRENCY_SYM_RE.search(val):
                with_symbol += 1
            else:
                plain_num += 1
        if non_num:
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="ERROR",
                    category="Data Types & Dates",
                    column=amount_col,
                    message=f"{len(non_num)} non-numeric value(s) found in currency column '{amount_col}'.",
                    recommendation="Clean free-text values in numeric revenue fields to prevent BI roll-up failures.",
                    affected_count=len(non_num),
                    affected_pct=(len(non_num) / total) * 100,
                    examples=non_num[: config.max_examples],
                )
            )
        if with_symbol > 0 and plain_num > 0:
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="WARNING",
                    category="Data Types & Dates",
                    column=amount_col,
                    message=f"Column '{amount_col}' mixes currency-prefixed strings ({with_symbol}) and plain numbers ({plain_num}).",
                    recommendation="Export raw numeric amounts with a separate Currency ISO column.",
                    affected_count=with_symbol + plain_num,
                    affected_pct=((with_symbol + plain_num) / total) * 100,
                    examples=[],
                )
            )

    return findings


def diff_schemas(
    baseline: ExportDataset,
    current: ExportDataset,
    config: AuditConfig,
) -> tuple[SchemaDiffResult, list[Finding]]:
    """CA008: Compare baseline vs current export for schema drift, renames, type shifts, and fill drops."""
    base_profiles = {p.name: p for p in profile_columns(baseline, config)}
    curr_profiles = {p.name: p for p in profile_columns(current, config)}

    base_set = set(baseline.headers)
    curr_set = set(current.headers)

    added = [h for h in current.headers if h not in base_set]
    dropped = [h for h in baseline.headers if h not in curr_set]
    shared = [h for h in current.headers if h in base_set]

    likely_renames: list[tuple[str, str, float]] = []
    used_added: set[str] = set()
    for d_col in dropped:
        best_match: str | None = None
        best_score = 0.0
        for a_col in added:
            if a_col in used_added:
                continue
            score = difflib.SequenceMatcher(None, _norm_header(d_col), _norm_header(a_col)).ratio()
            if score > best_score:
                best_score = score
                best_match = a_col
        if best_match and best_score >= 0.72:
            likely_renames.append((d_col, best_match, best_score))
            used_added.add(best_match)

    type_shifts: list[tuple[str, str, str]] = []
    fill_drops: list[tuple[str, float, float]] = []
    for col in shared:
        bp = base_profiles[col]
        cp = curr_profiles[col]
        if bp.inferred_type != "empty" and cp.inferred_type != "empty" and bp.inferred_type != cp.inferred_type:
            type_shifts.append((col, bp.inferred_type, cp.inferred_type))
        if bp.fill_rate - cp.fill_rate >= config.fill_drop_threshold - 1e-9:
            fill_drops.append((col, bp.fill_rate, cp.fill_rate))

    diff = SchemaDiffResult(
        baseline_source=baseline.source,
        current_source=current.source,
        baseline_rows=len(baseline.rows),
        current_rows=len(current.rows),
        added_columns=added,
        dropped_columns=dropped,
        likely_renames=likely_renames,
        type_shifts=type_shifts,
        fill_rate_drops=fill_drops,
    )

    findings: list[Finding] = []
    if dropped:
        findings.append(
            Finding(
                rule_id="CA008",
                severity="ERROR",
                category="Schema Drift",
                column=", ".join(dropped[: config.max_examples]),
                message=f"{len(dropped)} column(s) present in baseline were dropped in current export.",
                recommendation="Confirm whether downstream BI dashboards, syncs, or RevOps workflows depend on dropped columns.",
                affected_count=len(dropped),
                affected_pct=0.0,
                examples=dropped[: config.max_examples],
            )
        )
    if likely_renames:
        examples = [f"'{a}' -> '{b}' ({s:.2f})" for a, b, s in likely_renames[: config.max_examples]]
        findings.append(
            Finding(
                rule_id="CA008",
                severity="WARNING",
                category="Schema Drift",
                column=", ".join(a for a, _, _ in likely_renames[: config.max_examples]),
                message=f"{len(likely_renames)} dropped/added column pair(s) look like unannounced field renames.",
                recommendation="Update field mappings in integrations and warehouse loaders to match the renamed headers.",
                affected_count=len(likely_renames),
                affected_pct=0.0,
                examples=examples,
            )
        )
    if added:
        findings.append(
            Finding(
                rule_id="CA008",
                severity="INFO",
                category="Schema Drift",
                column=", ".join(added[: config.max_examples]),
                message=f"{len(added)} new column(s) added since baseline export.",
                recommendation="Document new properties in your CRM data dictionary and assign an owner.",
                affected_count=len(added),
                affected_pct=0.0,
                examples=added[: config.max_examples],
            )
        )
    if type_shifts:
        examples = [f"{col}: {old_t} -> {new_t}" for col, old_t, new_t in type_shifts[: config.max_examples]]
        findings.append(
            Finding(
                rule_id="CA008",
                severity="WARNING",
                category="Schema Drift",
                column=", ".join(col for col, _, _ in type_shifts[: config.max_examples]),
                message=f"{len(type_shifts)} column(s) changed inferred data type since baseline.",
                recommendation="Inspect recent imports or form edits introducing unexpected data types.",
                affected_count=len(type_shifts),
                affected_pct=0.0,
                examples=examples,
            )
        )
    if fill_drops:
        examples = [
            f"{col}: {old_r * 100:.1f}% -> {new_r * 100:.1f}%"
            for col, old_r, new_r in fill_drops[: config.max_examples]
        ]
        findings.append(
            Finding(
                rule_id="CA008",
                severity="ERROR",
                category="Schema Drift",
                column=", ".join(col for col, _, _ in fill_drops[: config.max_examples]),
                message=(
                    f"{len(fill_drops)} column(s) dropped in fill rate by >= "
                    f"{config.fill_drop_threshold * 100:.0f} percentage points."
                ),
                recommendation="Check for broken enrichment syncs, removed form fields, or failing lead-routing workflows.",
                affected_count=len(fill_drops),
                affected_pct=0.0,
                examples=examples,
            )
        )

    return diff, findings
