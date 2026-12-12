"""Deterministic CRM hygiene, deduplication, lifecycle, and schema-drift checks."""

from __future__ import annotations

import datetime as dt
import difflib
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

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
NUM_RE = re.compile(r"^[\$\€\£]?\s*-?\d[\d,]*(?:\.\d+)?$")
URL_RE = re.compile(r"^https?://", re.IGNORECASE)
BOOL_VALUES = {"true", "false", "yes", "no", "0", "1", "y", "n"}

LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:incorporated|inc|llc|l\.l\.c|corp|corporation|ltd|limited|co|company|gmbh|plc|lp|llp|pty|s\.a|sarl)\b\.?$",
    re.IGNORECASE,
)

DATE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("iso", re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$")),
    ("us_slash", re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?$", re.IGNORECASE)),
    ("dash_dmy", re.compile(r"^\d{1,2}-\d{1,2}-\d{4}$")),
    ("named_month", re.compile(r"^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}$", re.IGNORECASE)),
]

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
    if dialect == "hubspot" and lower.startswith("custom_"):
        return True
    if _norm_header(header) not in STANDARD_CRM_COLUMNS and lower not in STANDARD_CRM_COLUMNS:
        return True
    return False


def _match_date_format(value: str) -> str | None:
    for fmt_name, pattern in DATE_PATTERNS:
        if pattern.match(value):
            return fmt_name
    return None


def _parse_date(value: str) -> dt.date | None:
    v = value.strip()
    if not v:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})", v)
    if m:
        year = int(m.group(3))
        if year < 100:
            year += 2000
        try:
            return dt.date(year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"):
        try:
            return dt.datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    return None


def _parse_number(value: str) -> float | None:
    v = value.strip()
    if not v:
        return None
    cleaned = re.sub(r"^[\$\€\£]\s*", "", v).replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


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
    """Normalize company names by stripping punctuation, '&', and trailing legal suffixes."""
    val = raw.strip().lower().replace("&", " and ")
    val = re.sub(r"[^\w\s]", " ", val)
    val = re.sub(r"\s+", " ", val).strip()
    prev = None
    while val != prev:
        prev = val
        val = LEGAL_SUFFIX_RE.sub("", val).strip()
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


def _is_closed_stage(stage: str) -> bool:
    s = stage.strip().lower()
    return "closed" in s or s in {"won", "lost"}


def _infer_column_type(values: list[str]) -> str:
    non_empty = [v for v in values if v != ""]
    if not non_empty:
        return "empty"
    sample = non_empty[:200]
    n = len(sample)
    if sum(1 for v in sample if EMAIL_RE.match(v)) / n >= 0.8:
        return "email"
    if sum(1 for v in sample if URL_RE.match(v)) / n >= 0.8:
        return "url"
    if sum(1 for v in sample if v.lower() in BOOL_VALUES) / n >= 0.9:
        return "boolean"
    if sum(1 for v in sample if _match_date_format(v) is not None) / n >= 0.8:
        return "date"
    if sum(1 for v in sample if NUM_RE.match(v)) / n >= 0.85:
        return "numeric"
    return "string"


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
        by_alias: dict[str, set[str]] = defaultdict(set)
        for row in dataset.rows:
            em = row.get(email_col, "").strip().lower()
            if em and "@" in em:
                by_alias[_normalize_email_alias(em)].add(em)
        alias_dups = {k: sorted(v) for k, v in by_alias.items() if len(v) > 1}
        if alias_dups:
            examples = [" <-> ".join(vals[:3]) for vals in list(alias_dups.values())[: config.max_examples]]
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=email_col,
                    message=f"{len(alias_dups)} email alias duplicate group(s) (dot or +tag variants).",
                    recommendation="Normalize +tag and Gmail dot variants before merging leads.",
                    affected_count=len(alias_dups),
                    affected_pct=(len(alias_dups) / total) * 100,
                    examples=examples,
                )
            )

    # 3. Fuzzy duplicate contacts (blocked by corporate domain or normalized company name)
    if (first_col and last_col) or name_col:
        blocks: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        for idx, row in enumerate(dataset.rows):
            if first_col and last_col:
                full = f"{row.get(first_col, '').strip()} {row.get(last_col, '').strip()}".strip()
            else:
                full = row.get(name_col or "", "").strip()
            if len(full) < 4:
                continue
            em = row.get(email_col, "").strip().lower() if email_col else ""
            dom = ""
            if em and "@" in em:
                dom = em.split("@", 1)[1]
            elif domain_col:
                dom = _normalize_domain(row.get(domain_col, ""))
            comp_norm = _normalize_company_name(row.get(company_col, "")) if company_col else ""
            block_key = dom if (dom and dom not in FREEMAIL_DOMAINS) else comp_norm
            if not block_key:
                continue
            blocks[block_key].append((idx, full, em))

        fuzzy_pairs: list[str] = []
        fuzzy_count = 0
        for block_key, members in blocks.items():
            if len(members) < 2 or len(members) > 250:
                continue
            for i in range(len(members)):
                _, name_a, em_a = members[i]
                for j in range(i + 1, len(members)):
                    _, name_b, em_b = members[j]
                    if em_a and em_b and em_a == em_b:
                        continue
                    ratio = difflib.SequenceMatcher(None, name_a.lower(), name_b.lower()).ratio()
                    if ratio >= config.fuzzy_threshold:
                        fuzzy_count += 1
                        if len(fuzzy_pairs) < config.max_examples:
                            fuzzy_pairs.append(
                                f"'{name_a}' vs '{name_b}' @ {block_key} ({ratio:.2f})"
                            )
        if fuzzy_count > 0:
            findings.append(
                Finding(
                    rule_id="CA002",
                    severity="WARNING",
                    category="Deduplication",
                    column=name_col or f"{first_col} + {last_col}",
                    message=f"{fuzzy_count} likely fuzzy duplicate contact pair(s) within the same company/domain.",
                    recommendation="Review fuzzy pairs before bulk-merging; preserve primary email and activity history.",
                    affected_count=fuzzy_count,
                    affected_pct=(fuzzy_count / total) * 100,
                    examples=fuzzy_pairs,
                )
            )

    # 4. Duplicate company domains mapped to multiple company names
    if domain_col and company_col:
        dom_to_companies: dict[str, set[str]] = defaultdict(set)
        for row in dataset.rows:
            dom = _normalize_domain(row.get(domain_col, ""))
            comp = row.get(company_col, "").strip()
            if dom and dom not in FREEMAIL_DOMAINS and comp:
                dom_to_companies[dom].add(comp)
        multi_name_domains = {d: sorted(cs) for d, cs in dom_to_companies.items() if len(cs) > 1}
        if multi_name_domains:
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
                    affected_count=len(multi_name_domains),
                    affected_pct=(len(multi_name_domains) / total) * 100,
                    examples=examples,
                )
            )

    # 5. Normalized company name variants (legal suffixes Inc/LLC/Corp, &, ALL-CAPS)
    if company_col:
        norm_to_raw: dict[str, set[str]] = defaultdict(set)
        for row in dataset.rows:
            raw_c = row.get(company_col, "").strip()
            if not raw_c:
                continue
            norm_c = _normalize_company_name(raw_c)
            if norm_c:
                norm_to_raw[norm_c].add(raw_c)
        suffix_dups = {k: sorted(v) for k, v in norm_to_raw.items() if len(v) > 1}
        if suffix_dups:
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
                    affected_count=len(suffix_dups),
                    affected_pct=(len(suffix_dups) / total) * 100,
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
        if not EMAIL_RE.match(em):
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
            stage = row.get(deal_stage_col, "").strip().lower()
            if "closed won" in stage or stage == "closedwon" or stage == "won":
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
                cdate = _parse_date(row.get(close_date_col, ""))
                if cdate is not None and cdate < today_date:
                    past_due.append(f"{_row_ref(idx, row)} (Close Date {cdate.isoformat()})")
                    row_at_risk = True

            if activity_col:
                adate = _parse_date(row.get(activity_col, ""))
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
    for cand in core_candidates:
        col = _find_column(dataset.headers, [cand])
        if not col or col in checked:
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
            for v in raw_counts:
                lower_to_raw[v.strip().lower()].add(v)
            synonym_hits: list[str] = []
            for group in COUNTRY_SYNONYM_GROUPS:
                present = [raw for key in group if key in lower_to_raw for raw in sorted(lower_to_raw[key])]
                if len(set(present)) > 1:
                    synonym_hits.append(" / ".join(f"'{p}'" for p in sorted(set(present))[:4]))
            if synonym_hits:
                findings.append(
                    Finding(
                        rule_id="CA006",
                        severity="WARNING",
                        category="Standardization",
                        column=col,
                        message=f"Country column '{col}' mixes synonym formats ({len(synonym_hits)} group(s)).",
                        recommendation="Standardize Country values to ISO-3166 alpha-2 codes or a single canonical country list.",
                        affected_count=len(synonym_hits),
                        affected_pct=0.0,
                        examples=synonym_hits[: config.max_examples],
                    )
                )

    return findings


def check_dates_and_currency(dataset: ExportDataset, config: AuditConfig) -> list[Finding]:
    """CA007: Mixed date formats, impossible date ordering, and mixed currency formats."""
    findings: list[Finding] = []
    total = len(dataset.rows)
    if total == 0:
        return findings

    for header in dataset.headers:
        if not any(tok in header.lower() for tok in ("date", "created", "updated", "closed", "contacted")):
            continue
        fmt_counts: Counter[str] = Counter()
        for row in dataset.rows:
            val = row.get(header, "").strip()
            if not val:
                continue
            fmt = _match_date_format(val)
            if fmt:
                fmt_counts[fmt] += 1
        if len(fmt_counts) > 1:
            examples = [f"{k}: {v} rows" for k, v in fmt_counts.most_common()]
            findings.append(
                Finding(
                    rule_id="CA007",
                    severity="WARNING",
                    category="Data Types & Dates",
                    column=header,
                    message=f"Date column '{header}' mixes {len(fmt_counts)} different date formats.",
                    recommendation="Standardize exported dates to ISO-8601 (YYYY-MM-DD) before warehouse or BI ingestion.",
                    affected_count=sum(fmt_counts.values()),
                    affected_pct=(sum(fmt_counts.values()) / total) * 100,
                    examples=examples[: config.max_examples],
                )
            )

    create_col = _find_column(dataset.headers, ["Create Date", "createdate", "CreatedDate"])
    close_col = _find_column(dataset.headers, ["Close Date", "closedate", "CloseDate"])
    if create_col and close_col:
        impossible: list[str] = []
        for idx, row in enumerate(dataset.rows):
            c_dt = _parse_date(row.get(create_col, ""))
            cl_dt = _parse_date(row.get(close_col, ""))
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
            if re.match(r"^[\$\€\£]", val):
                with_symbol += 1
            elif _parse_number(val) is not None:
                plain_num += 1
            else:
                non_num.append(val)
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
        elif with_symbol > 0 and plain_num > 0:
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
        if bp.fill_rate - cp.fill_rate >= config.fill_drop_threshold:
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
