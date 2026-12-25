"""Terminal, Executive Markdown, and JSON formatters for crm-export-audit."""

from __future__ import annotations

import json

from .models import AuditReport, SchemaDiffResult


def _fmt_money(value: float) -> str:
    return f"${value:,.0f}"


def _md_cell(value: str) -> str:
    """Escape pipes and newlines for safe Markdown table cells."""
    return str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|")


def format_text(report: AuditReport) -> str:
    """Render a clean ASCII-safe terminal report."""
    lines: list[str] = []
    lines.append("crm-export-audit health scorecard")
    lines.append("=" * 68)
    lines.append(f"Source          : {report.source} ({report.file_format.upper()}, dialect: {report.crm_dialect})")
    lines.append(f"Records / Fields: {report.row_count} rows | {report.column_count} columns")
    lines.append(
        f"Verdict         : {report.verdict}  |  Health Score: {report.score}/100 (Grade {report.grade})"
    )
    dim_parts = [f"{k}: {v}" for k, v in report.dimension_scores.items()]
    lines.append("Dimensions      : " + " | ".join(dim_parts))

    top_recovery = sorted(
        ((dim, pts) for dim, pts in report.score_recovery.items() if pts > 0),
        key=lambda kv: -kv[1],
    )
    if top_recovery:
        rec_str = ", ".join(f"{dim} (+{pts} pts)" for dim, pts in top_recovery[:3])
        lines.append(f"Fix First       : {rec_str}")

    if report.pipeline_summary is not None:
        ps = report.pipeline_summary
        lines.append(
            f"Open Pipeline   : {ps.open_deals} deal(s) totaling {_fmt_money(ps.open_pipeline_value)} "
            f"| At-Risk: {ps.at_risk_deals} deal(s) ({_fmt_money(ps.at_risk_value)})"
        )
        for row in ps.by_stage:
            lines.append(f"  - {row['stage']:<20s} {row['deals']:>3d} deal(s)   {_fmt_money(row['value'])}")

    lines.append("-" * 68)

    if not report.findings:
        lines.append("[PASS] No CRM hygiene or schema-drift issues detected.")
    else:
        for f in report.findings:
            tag = {"ERROR": "ERR ", "WARNING": "WARN", "INFO": "INFO"}.get(f.severity, "INFO")
            col_part = f" [{f.column}]" if f.column else ""
            lines.append(f"[{tag}] {f.rule_id}{col_part}: {f.message}")
            if f.examples:
                lines.append("       Examples: " + "; ".join(f.examples))
            lines.append(f"       -> {f.recommendation}")

    lines.append("-" * 68)
    lines.append(
        f"Summary: {report.error_count} error(s), {report.warning_count} warning(s), {report.info_count} info"
    )
    return "\n".join(lines) + "\n"


def format_markdown(report: AuditReport) -> str:
    """Render an Executive Markdown CRM Health Scorecard."""
    lines: list[str] = []
    lines.append("# CRM Export Health Scorecard")
    lines.append("")
    lines.append(f"- **Source:** `{report.source}` (`{report.file_format.upper()}` / `{report.crm_dialect}`)")
    lines.append(f"- **Scope:** {report.row_count} records across {report.column_count} columns")
    lines.append(f"- **Overall Health Score:** **{report.score}/100 (Grade {report.grade})** — Verdict: **{report.verdict}**")
    lines.append(
        f"- **Findings:** {report.error_count} error(s), {report.warning_count} warning(s), {report.info_count} info"
    )
    lines.append("")
    lines.append("## Dimension Scorecard")
    lines.append("")
    lines.append("| Dimension | Score | Potential Recovery | Status |")
    lines.append("| :--- | :---: | :---: | :--- |")
    for dim, score in report.dimension_scores.items():
        status = "Healthy" if score >= 90 else ("Needs Attention" if score >= 70 else "At Risk")
        rec = report.score_recovery.get(dim, 0)
        rec_label = f"+{rec} pts" if rec > 0 else "—"
        lines.append(f"| {_md_cell(dim)} | {score}/100 | {rec_label} | {_md_cell(status)} |")
    lines.append("")

    if report.pipeline_summary is not None:
        ps = report.pipeline_summary
        lines.append("## Open Pipeline & Revenue at Risk")
        lines.append("")
        lines.append(
            f"- **Open Pipeline:** {ps.open_deals} deal(s) totaling **{_fmt_money(ps.open_pipeline_value)}**"
        )
        lines.append(
            f"- **At-Risk Pipeline:** {ps.at_risk_deals} deal(s) totaling **{_fmt_money(ps.at_risk_value)}** "
            f"({ps.past_due_deals} past-due, {ps.stale_deals} stale activity, {ps.missing_next_step_deals} missing Next Step)"
        )
        lines.append("")
        lines.append("| Stage | Open Deals | Pipeline Value |")
        lines.append("| :--- | :---: | :---: |")
        for row in ps.by_stage:
            lines.append(f"| {_md_cell(row['stage'])} | {row['deals']} | {_fmt_money(row['value'])} |")
        lines.append("")

    lines.append("## Prioritized Findings")
    lines.append("")
    if not report.findings:
        lines.append("No CRM hygiene or schema-drift issues detected.")
    else:
        lines.append("| Severity | Rule | Column | Finding | Recommendation |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for f in report.findings:
            col = f"`{_md_cell(f.column)}`" if f.column else "—"
            ex = f" *(e.g. {_md_cell(', '.join(f.examples[:3]))})*" if f.examples else ""
            msg = _md_cell(f.message)
            rec = _md_cell(f.recommendation)
            lines.append(f"| **{_md_cell(f.severity)}** | `{_md_cell(f.rule_id)}` | {col} | {msg}{ex} | {rec} |")
    lines.append("")

    if report.schema_diff is not None:
        sd = report.schema_diff
        lines.append("## Schema Drift Summary")
        lines.append("")
        lines.append(f"- **Baseline:** `{sd.baseline_source}` ({sd.baseline_rows} rows)")
        lines.append(f"- **Current:** `{sd.current_source}` ({sd.current_rows} rows)")
        lines.append(f"- **Added columns:** {', '.join(f'`{c}`' for c in sd.added_columns) or 'None'}")
        lines.append(f"- **Dropped columns:** {', '.join(f'`{c}`' for c in sd.dropped_columns) or 'None'}")
        if sd.likely_renames:
            renames = ", ".join(f"`{a}` -> `{b}` ({s:.2f})" for a, b, s in sd.likely_renames)
            lines.append(f"- **Likely renames:** {renames}")
        if sd.type_shifts:
            shifts = ", ".join(f"`{c}` ({o} -> {n})" for c, o, n in sd.type_shifts)
            lines.append(f"- **Type shifts:** {shifts}")
        if sd.fill_rate_drops:
            drops = ", ".join(f"`{c}` ({o * 100:.1f}% -> {n * 100:.1f}%)" for c, o, n in sd.fill_rate_drops)
            lines.append(f"- **Fill-rate drops:** {drops}")
        lines.append("")

    lines.append("## Field Completeness Profile")
    lines.append("")
    lines.append("| Field | Type | Custom | Fill Rate | Non-Empty | Distinct |")
    lines.append("| :--- | :--- | :---: | :---: | :---: | :---: |")
    for p in sorted(report.column_profiles, key=lambda c: c.fill_rate):
        custom_flag = "Yes" if p.is_custom else "No"
        lines.append(
            f"| `{_md_cell(p.name)}` | `{_md_cell(p.inferred_type)}` | {custom_flag} | {p.fill_rate * 100:.1f}% | "
            f"{p.non_empty}/{p.total_rows} | {p.distinct_count} |"
        )
    lines.append("")
    return "\n".join(lines)


def format_json(report: AuditReport) -> str:
    """Render structured JSON output."""
    return json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n"


def format_diff_text(diff: SchemaDiffResult, findings: list) -> str:
    """Render terminal output for standalone `diff` command."""
    lines: list[str] = []
    lines.append("crm-export-audit schema diff")
    lines.append("=" * 68)
    lines.append(f"Baseline        : {diff.baseline_source} ({diff.baseline_rows} rows)")
    lines.append(f"Current         : {diff.current_source} ({diff.current_rows} rows)")
    lines.append(
        f"Changes         : +{len(diff.added_columns)} added | -{len(diff.dropped_columns)} dropped | "
        f"{len(diff.likely_renames)} likely rename(s) | {len(diff.type_shifts)} type shift(s) | "
        f"{len(diff.fill_rate_drops)} fill drop(s)"
    )
    lines.append("-" * 68)
    if not findings:
        lines.append("[PASS] No schema drift detected between baseline and current exports.")
    else:
        for f in findings:
            tag = {"ERROR": "ERR ", "WARNING": "WARN", "INFO": "INFO"}.get(f.severity, "INFO")
            lines.append(f"[{tag}] {f.rule_id}: {f.message}")
            if f.examples:
                lines.append("       Details: " + "; ".join(f.examples))
            lines.append(f"       -> {f.recommendation}")
    lines.append("-" * 68)
    return "\n".join(lines) + "\n"


def format_diff_markdown(diff: SchemaDiffResult, findings: list) -> str:
    """Render Markdown output for standalone `diff` command."""
    lines: list[str] = []
    lines.append("# CRM Schema Drift Report")
    lines.append("")
    lines.append(f"- **Baseline:** `{diff.baseline_source}` ({diff.baseline_rows} rows)")
    lines.append(f"- **Current:** `{diff.current_source}` ({diff.current_rows} rows)")
    lines.append(f"- **Added columns:** {', '.join(f'`{c}`' for c in diff.added_columns) or 'None'}")
    lines.append(f"- **Dropped columns:** {', '.join(f'`{c}`' for c in diff.dropped_columns) or 'None'}")
    lines.append("")
    if not findings:
        lines.append("No schema drift detected.")
    else:
        lines.append("| Severity | Rule | Finding | Recommendation |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for f in findings:
            ex = f" *(e.g. {_md_cell(', '.join(f.examples[:3]))})*" if f.examples else ""
            lines.append(
                f"| **{_md_cell(f.severity)}** | `{_md_cell(f.rule_id)}` | "
                f"{_md_cell(f.message)}{ex} | {_md_cell(f.recommendation)} |"
            )
    lines.append("")
    return "\n".join(lines)
