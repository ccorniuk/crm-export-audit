"""Orchestrator and deterministic CRM Health Scorecard engine."""

from __future__ import annotations

import datetime as dt

from .models import AuditConfig, AuditReport, ExportDataset, Finding, PipelineSummary, SchemaDiffResult
from .rules import (
    check_completeness,
    check_dates_and_currency,
    check_duplicates,
    check_email_hygiene,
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


def _compute_scores(findings: list[Finding]) -> tuple[int, dict[str, int], dict[str, int]]:
    penalties: dict[str, int] = {dim: 0 for dim in DIMENSION_BUCKETS}
    for f in findings:
        weight = 15 if f.severity == "ERROR" else (7 if f.severity == "WARNING" else 2)
        for dim, categories in DIMENSION_BUCKETS.items():
            if f.category in categories:
                penalties[dim] += weight
                break

    dim_scores = {dim: max(0, 100 - pen) for dim, pen in penalties.items()}
    overall = round(sum(dim_scores.values()) / len(dim_scores))

    # Points recovered on overall 0-100 score if each dimension is cleaned to 100
    score_recovery: dict[str, int] = {}
    for dim, ds in dim_scores.items():
        if ds < 100:
            hypothetical = dict(dim_scores)
            hypothetical[dim] = 100
            recovered = round(sum(hypothetical.values()) / len(hypothetical)) - overall
            score_recovery[dim] = max(0, recovered)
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
