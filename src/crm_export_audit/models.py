"""Data models and configuration for crm-export-audit."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


RULE_CATALOG: dict[str, dict[str, str]] = {
    "CA001": {
        "severity": "WARN",
        "category": "Schema Hygiene",
        "summary": "Zombie or low-fill fields (0% empty columns, low-fill custom fields, single-value constants).",
    },
    "CA002": {
        "severity": "ERR",
        "category": "Deduplication",
        "summary": "Exact duplicate emails, Gmail/alias duplicates, duplicate company domains/names (Inc/LLC/ALL-CAPS), and fuzzy duplicate contacts.",
    },
    "CA003": {
        "severity": "WARN",
        "category": "Contact Hygiene",
        "summary": "Malformed email addresses, role-based inboxes (info@, sales@), and personal freemail domains in B2B exports.",
    },
    "CA004": {
        "severity": "ERR",
        "category": "Lifecycle & Pipeline",
        "summary": "Unmapped stages, Closed Won with $0 amount, past-due or stale open deals, missing Next Step, and contradictory stage states.",
    },
    "CA005": {
        "severity": "WARN",
        "category": "Completeness",
        "summary": "Missing required core fields (Email, Owner, Lifecycle Stage, Company/Account) and orphan/unassigned records.",
    },
    "CA006": {
        "severity": "WARN",
        "category": "Standardization",
        "summary": "Picklist casing, whitespace, and synonym drift (e.g. 'Paid Search' vs 'paid search', 'US' vs 'USA').",
    },
    "CA007": {
        "severity": "WARN",
        "category": "Data Types & Dates",
        "summary": "Mixed date formats in one column, impossible date order (Close Date before Create Date), and mixed currency formatting.",
    },
    "CA008": {
        "severity": "ERR",
        "category": "Schema Drift",
        "summary": "Added, dropped, or likely renamed columns, inferred type shifts, and sharp fill-rate drops vs. a baseline export.",
    },
}


@dataclass
class AuditConfig:
    """Configurable thresholds and CRM schema expectations."""

    crm: str = "auto"  # auto | hubspot | salesforce | generic
    zombie_threshold: float = 0.05  # < 5% fill rate flagged as zombie
    fuzzy_threshold: float = 0.88  # SequenceMatcher ratio for fuzzy contact dupes
    required_fill_threshold: float = 0.90  # Warn if core fields fall below 90%
    fill_drop_threshold: float = 0.20  # Flag >= 20 percentage-point drop vs baseline
    stale_open_days: int = 30  # Open deals with no activity in N days
    flag_freemail: bool = True
    flag_role_emails: bool = True
    max_examples: int = 5
    required_fields: list[str] = field(default_factory=list)
    custom_fields: list[str] = field(default_factory=list)
    allowed_lifecycle_stages: list[str] = field(default_factory=list)
    allowed_deal_stages: list[str] = field(default_factory=list)
    picklist_columns: list[str] = field(default_factory=list)
    ignore_rules: list[str] = field(default_factory=list)

    @classmethod
    def from_file(cls, path: Path) -> "AuditConfig":
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError(f"Config file must contain a JSON object: {path}")
        valid_fields = set(cls.__dataclass_fields__.keys())
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key in valid_fields:
                kwargs[key] = value
        cls._validate_fields(kwargs, path)
        return cls(**kwargs)

    @staticmethod
    def _validate_fields(kwargs: dict[str, Any], path: Path) -> None:
        if "crm" in kwargs:
            if not isinstance(kwargs["crm"], str) or kwargs["crm"] not in {
                "auto",
                "hubspot",
                "salesforce",
                "generic",
            }:
                raise ValueError(
                    f"Invalid 'crm' in {path}: expected one of auto, hubspot, salesforce, generic"
                )
        for pct_field in (
            "zombie_threshold",
            "fuzzy_threshold",
            "required_fill_threshold",
            "fill_drop_threshold",
        ):
            if pct_field in kwargs:
                val = kwargs[pct_field]
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError(f"Invalid '{pct_field}' in {path}: expected a number between 0.0 and 1.0")
                if not (0.0 <= float(val) <= 1.0):
                    raise ValueError(f"Invalid '{pct_field}' in {path}: must be between 0.0 and 1.0")
                kwargs[pct_field] = float(val)
        for int_field, minimum in (("stale_open_days", 0), ("max_examples", 1)):
            if int_field in kwargs:
                val = kwargs[int_field]
                if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
                    raise ValueError(f"Invalid '{int_field}' in {path}: expected an integer >= {minimum}")
        for bool_field in ("flag_freemail", "flag_role_emails"):
            if bool_field in kwargs and not isinstance(kwargs[bool_field], bool):
                raise ValueError(f"Invalid '{bool_field}' in {path}: expected a boolean")
        for list_field in (
            "required_fields",
            "custom_fields",
            "allowed_lifecycle_stages",
            "allowed_deal_stages",
            "picklist_columns",
            "ignore_rules",
        ):
            if list_field in kwargs:
                val = kwargs[list_field]
                if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
                    raise ValueError(f"Invalid '{list_field}' in {path}: expected a list of strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "crm": self.crm,
            "zombie_threshold": self.zombie_threshold,
            "fuzzy_threshold": self.fuzzy_threshold,
            "required_fill_threshold": self.required_fill_threshold,
            "fill_drop_threshold": self.fill_drop_threshold,
            "stale_open_days": self.stale_open_days,
            "flag_freemail": self.flag_freemail,
            "flag_role_emails": self.flag_role_emails,
            "max_examples": self.max_examples,
            "required_fields": self.required_fields,
            "custom_fields": self.custom_fields,
            "allowed_lifecycle_stages": self.allowed_lifecycle_stages,
            "allowed_deal_stages": self.allowed_deal_stages,
            "picklist_columns": self.picklist_columns,
            "ignore_rules": self.ignore_rules,
        }


@dataclass
class Finding:
    """Single deterministic audit finding."""

    rule_id: str
    severity: str  # ERROR | WARNING | INFO
    category: str
    message: str
    recommendation: str
    column: str | None = None
    affected_count: int = 0
    affected_pct: float = 0.0
    examples: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "category": self.category,
            "column": self.column,
            "message": self.message,
            "recommendation": self.recommendation,
            "affected_count": self.affected_count,
            "affected_pct": round(self.affected_pct, 2),
            "examples": self.examples,
        }


@dataclass
class ColumnProfile:
    """Summary statistics for a single exported column."""

    name: str
    non_empty: int
    total_rows: int
    fill_rate: float
    distinct_count: int
    inferred_type: str  # empty | numeric | date | email | url | boolean | string
    is_custom: bool = False
    sample_values: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "non_empty": self.non_empty,
            "total_rows": self.total_rows,
            "fill_rate": round(self.fill_rate * 100, 2),
            "distinct_count": self.distinct_count,
            "inferred_type": self.inferred_type,
            "is_custom": self.is_custom,
            "sample_values": self.sample_values,
        }


@dataclass
class PipelineSummary:
    """Open pipeline breakdown and quantified revenue-at-risk metrics."""

    open_deals: int
    open_pipeline_value: float
    at_risk_deals: int
    at_risk_value: float
    past_due_deals: int
    stale_deals: int
    missing_next_step_deals: int
    by_stage: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_deals": self.open_deals,
            "open_pipeline_value": round(self.open_pipeline_value, 2),
            "at_risk_deals": self.at_risk_deals,
            "at_risk_value": round(self.at_risk_value, 2),
            "past_due_deals": self.past_due_deals,
            "stale_deals": self.stale_deals,
            "missing_next_step_deals": self.missing_next_step_deals,
            "by_stage": self.by_stage,
        }


@dataclass
class SchemaDiffResult:
    """Comparison between a baseline export and a current export."""

    baseline_source: str
    current_source: str
    baseline_rows: int
    current_rows: int
    added_columns: list[str] = field(default_factory=list)
    dropped_columns: list[str] = field(default_factory=list)
    likely_renames: list[tuple[str, str, float]] = field(default_factory=list)
    type_shifts: list[tuple[str, str, str]] = field(default_factory=list)
    fill_rate_drops: list[tuple[str, float, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_source": self.baseline_source,
            "current_source": self.current_source,
            "baseline_rows": self.baseline_rows,
            "current_rows": self.current_rows,
            "added_columns": self.added_columns,
            "dropped_columns": self.dropped_columns,
            "likely_renames": [
                {"from": a, "to": b, "similarity": round(score, 2)}
                for a, b, score in self.likely_renames
            ],
            "type_shifts": [
                {"column": col, "from": old_t, "to": new_t}
                for col, old_t, new_t in self.type_shifts
            ],
            "fill_rate_drops": [
                {
                    "column": col,
                    "baseline_pct": round(old_r * 100, 1),
                    "current_pct": round(new_r * 100, 1),
                }
                for col, old_r, new_r in self.fill_rate_drops
            ],
        }


@dataclass
class ExportDataset:
    """Normalized in-memory representation of an exported CRM table."""

    source: str
    file_format: str  # csv | json
    crm_dialect: str  # hubspot | salesforce | generic
    headers: list[str]
    rows: list[dict[str, str]]
    delimiter: str | None = None
    duplicate_headers: list[str] = field(default_factory=list)
    empty_header_count: int = 0
    raw_header_warning: str | None = None


@dataclass
class AuditReport:
    """Full CRM audit output with executive health scorecard."""

    source: str
    file_format: str
    crm_dialect: str
    row_count: int
    column_count: int
    score: int
    grade: str
    verdict: str  # PASS | WARN | FAIL
    dimension_scores: dict[str, int]
    score_recovery: dict[str, int]
    column_profiles: list[ColumnProfile]
    findings: list[Finding]
    pipeline_summary: PipelineSummary | None = None
    schema_diff: SchemaDiffResult | None = None

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "ERROR")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "WARNING")

    @property
    def info_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "INFO")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": self.source,
            "file_format": self.file_format,
            "crm_dialect": self.crm_dialect,
            "row_count": self.row_count,
            "column_count": self.column_count,
            "score": self.score,
            "grade": self.grade,
            "verdict": self.verdict,
            "summary": {
                "errors": self.error_count,
                "warnings": self.warning_count,
                "info": self.info_count,
            },
            "dimension_scores": self.dimension_scores,
            "score_recovery": self.score_recovery,
            "findings": [f.to_dict() for f in self.findings],
            "columns": [c.to_dict() for c in self.column_profiles],
        }
        if self.pipeline_summary is not None:
            payload["pipeline_summary"] = self.pipeline_summary.to_dict()
        if self.schema_diff is not None:
            payload["schema_diff"] = self.schema_diff.to_dict()
        return payload
