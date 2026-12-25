"""Orchestrator and deterministic CRM Health Scorecard engine."""

from __future__ import annotations

import datetime as dt
import math

from .models import AuditConfig, AuditReport, ExportDataset, Finding, PipelineSummary, SchemaDiffResult
from .rules import (
    check_completeness,
    check_dates_and_currency,
    check_duplicates,
    check_email_hygiene,
    check_export_structure,
    check_lifecycle_and_pipeline,
    check_picklist_drift,
    check_zombie_fields,
    diff_schemas,
    profile_columns,
)


DIMENSION_BUCKETS: dict[str, set[str]] = {
    "Schema Hygiene": {"Schema Hygiene", "Schema Drift"},
    "Deduplication": {"Deduplication"},
    "Lifecycle & Pipeline": {"Lifecycle & Pipeline"},
    "Completeness & Standardization": {"Completeness", "Standardization", "Contact Hygiene", "Data Types & Dates"},
}


def _score_to_grade(score: int) -> str:
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def _finding_penalty(f: Finding) -> int:
    """Scale penalty continuously with affected_pct; use fixed weight for schema-level findings."""
    pct = min(100.0, max(0.0, f.affected_pct))
    if pct <= 0.0:
        return 15 if f.severity == "ERROR" else (7 if f.severity == "WARNING" else 2)

    if f.severity == "ERROR":
        # <0.1% -> 2-4 pts, 5% -> ~34 pts, 20% -> ~87 pts, >=25% -> 100 pts
        return int(round(min(100.0, 2.0 + 2.0 * pct + 10.0 * math.sqrt(pct))))
    if f.severity == "WARNING":
        # <0.1% -> 1-2 pts, 5% -> ~16 pts, 20% -> ~39 pts, 50% -> ~76 pts
        return int(round(min(85.0, 1.0 + 0.8 * pct + 5.0 * math.sqrt(pct))))
    return int(round(min(5.0, 1.0 + 0.04 * pct)))


def _compute_scores(findings: list[Finding]) -> tuple[int, dict[str, int], dict[str, int]]:
    penalties: dict[str, int] = {dim: 0 for dim in DIMENSION_BUCKETS}
    max_error_pct_by_dim: dict[str, float] = {dim: 0.0 for dim in DIMENSION_BUCKETS}

    for f in findings:
        weight = _finding_penalty(f)
        for dim, categories in DIMENSION_BUCKETS.items():
            if f.category in categories:
                penalties[dim] += weight
                if f.severity == "ERROR" and f.affected_pct > max_error_pct_by_dim[dim]:
                    max_error_pct_by_dim[dim] = f.affected_pct
                break

    dim_scores = {dim: max(0, 100 - pen) for dim, pen in penalties.items()}
    overall = round(sum(dim_scores.values()) / len(dim_scores))

    # Severe prevalence cap: a half-corrupted or empty export can never score A/B/C.
    worst_error_pct = max(max_error_pct_by_dim.values(), default=0.0)
    if worst_error_pct >= 50.0:
        overall = min(overall, 59)
    elif worst_error_pct >= 30.0:
        overall = min(overall, 65)

    # Points recovered on overall 0-100 score if each dimension is cleaned to 100
    score_recovery: dict[str, int] = {}
    for dim, ds in dim_scores.items():
        if ds < 100:
            hypothetical = dict(dim_scores)
            hypothetical[dim] = 100
            hyp_overall = round(sum(hypothetical.values()) / len(hypothetical))
            other_worst = max(
                (pct for d, pct in max_error_pct_by_dim.items() if d != dim),
                default=0.0,
            )
            if other_worst >= 50.0:
                hyp_overall = min(hyp_overall, 59)
            elif other_worst >= 30.0:
                hyp_overall = min(hyp_overall, 65)
            score_recovery[dim] = max(0, hyp_overall - overall)
        else:
            score_recovery[dim] = 0

    return overall, dim_scores, score_recovery


def run_audit(
    dataset: ExportDataset,
    config: AuditConfig | None = None,
    *,
    baseline: ExportDataset | None = None,
    today: dt.date | None = None,
) -> AuditReport:
    """Run the full read-only CRM export audit and return a scored report."""
    cfg = config or AuditConfig()
    ignored = {r.upper() for r in cfg.ignore_rules}
    profiles = profile_columns(dataset, cfg)

    findings: list[Finding] = []
    findings.extend(check_export_structure(dataset, ignored))
    if "CA001" not in ignored:
        findings.extend(check_zombie_fields(profiles, cfg))
    if "CA002" not in ignored:
        findings.extend(check_duplicates(dataset, cfg))
    if "CA003" not in ignored:
        findings.extend(check_email_hygiene(dataset, cfg))

    pipeline_summary: PipelineSummary | None = None
    if "CA004" not in ignored:
        lc_findings, pipeline_summary = check_lifecycle_and_pipeline(dataset, cfg, today=today)
        findings.extend(lc_findings)

    if "CA005" not in ignored:
        findings.extend(check_completeness(dataset, profiles, cfg))
    if "CA006" not in ignored:
        findings.extend(check_picklist_drift(dataset, cfg))
    if "CA007" not in ignored:
        findings.extend(check_dates_and_currency(dataset, cfg))

    schema_diff: SchemaDiffResult | None = None
    if baseline is not None and "CA008" not in ignored:
        schema_diff, diff_findings = diff_schemas(baseline, dataset, cfg)
        findings.extend(diff_findings)

    severity_rank = {"ERROR": 0, "WARNING": 1, "INFO": 2}
    findings.sort(key=lambda f: (severity_rank.get(f.severity, 3), f.rule_id, f.column or ""))

    score, dim_scores, score_recovery = _compute_scores(findings)
    grade = _score_to_grade(score)
    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")
    if errors > 0 or score < 70:
        verdict = "FAIL"
    elif warnings > 0 or score < 90:
        verdict = "WARN"
    else:
        verdict = "PASS"

    return AuditReport(
        source=dataset.source,
        file_format=dataset.file_format,
        crm_dialect=dataset.crm_dialect,
        row_count=len(dataset.rows),
        column_count=len(dataset.headers),
        score=score,
        grade=grade,
        verdict=verdict,
        dimension_scores=dim_scores,
        score_recovery=score_recovery,
        column_profiles=profiles,
        findings=findings,
        pipeline_summary=pipeline_summary,
        schema_diff=schema_diff,
    )
