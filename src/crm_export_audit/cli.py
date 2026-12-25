"""Command-line interface for crm-export-audit."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .formatters import (
    format_diff_markdown,
    format_diff_text,
    format_json,
    format_markdown,
    format_text,
)
from .loader import load_export
from .models import RULE_CATALOG, AuditConfig
from .rules import diff_schemas
from .scorer import run_audit


def _write_output(text: str, output_path: str | None) -> None:
    if output_path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _print_rules() -> None:
    print("crm-export-audit built-in rules")
    print("=" * 68)
    for rule_id, meta in RULE_CATALOG.items():
        print(f"{rule_id} [{meta['severity']:4s}] ({meta['category']}): {meta['summary']}")


def _cmd_audit(args: argparse.Namespace) -> int:
    cfg = AuditConfig.from_file(Path(args.config)) if args.config else AuditConfig()
    if args.crm != "auto":
        cfg.crm = args.crm
    if args.zombie_threshold is not None:
        cfg.zombie_threshold = args.zombie_threshold
    if args.fuzzy_threshold is not None:
        cfg.fuzzy_threshold = args.fuzzy_threshold
    if args.max_examples is not None:
        cfg.max_examples = args.max_examples
    if args.stale_days is not None:
        cfg.stale_open_days = args.stale_days
    if args.no_freemail:
        cfg.flag_freemail = False

    dataset = load_export(args.file, input_format=args.input_format, crm=cfg.crm)
    baseline_ds = (
        load_export(args.baseline, input_format="auto", crm=cfg.crm)
        if args.baseline
        else None
    )

    report = run_audit(dataset, cfg, baseline=baseline_ds)

    if args.format == "json":
        rendered = format_json(report)
    elif args.format == "markdown":
        rendered = format_markdown(report)
    else:
        rendered = format_text(report)

    _write_output(rendered, args.output)

    if args.min_score is not None and report.score < args.min_score:
        return 1
    if report.error_count > 0:
        return 1
    if args.strict and report.warning_count > 0:
        return 1
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    cfg = AuditConfig.from_file(Path(args.config)) if args.config else AuditConfig()
    if args.fill_drop_threshold is not None:
        cfg.fill_drop_threshold = args.fill_drop_threshold

    baseline = load_export(args.baseline, crm=cfg.crm)
    current = load_export(args.current, crm=cfg.crm)
    diff, findings = diff_schemas(baseline, current, cfg)

    if args.format == "json":
        rendered = json.dumps(
            {"schema_diff": diff.to_dict(), "findings": [f.to_dict() for f in findings]},
            indent=2,
            ensure_ascii=False,
        ) + "\n"
    elif args.format == "markdown":
        rendered = format_diff_markdown(diff, findings)
    else:
        rendered = format_diff_text(diff, findings)

    _write_output(rendered, args.output)

    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")
    if errors > 0:
        return 1
    if args.strict and warnings > 0:
        return 1
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.output)
    if target.exists() and not args.force:
        sys.stderr.write(f"Config already exists: {target} (pass --force to overwrite)\n")
        return 1
    sample = AuditConfig(
        crm="auto",
        required_fields=["Email", "Lifecycle Stage", "Contact Owner", "Company"],
        allowed_lifecycle_stages=[
            "Subscriber",
            "Lead",
            "Marketing Qualified Lead",
            "Sales Qualified Lead",
            "Opportunity",
            "Customer",
        ],
        allowed_deal_stages=[
            "Qualification",
            "Discovery",
            "Proposal",
            "Negotiation",
            "Closed Won",
            "Closed Lost",
        ],
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(sample.to_dict(), indent=2) + "\n", encoding="utf-8")
    print(f"Wrote sample config to {target}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crm-export-audit",
        description="100% local, read-only CRM hygiene and schema-drift auditor for HubSpot/Salesforce CSV & JSON exports.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--list-rules", action="store_true", help="List all built-in audit rules and exit.")

    sub = parser.add_subparsers(dest="command")

    # audit subcommand
    p_audit = sub.add_parser("audit", help="Audit a CRM CSV/JSON export (or '-' for stdin).")
    p_audit.add_argument("file", help="Path to CSV/JSON export file, or '-' to read from stdin.")
    p_audit.add_argument("--baseline", help="Optional baseline CSV/JSON export to detect schema drift (CA008).")
    p_audit.add_argument("--crm", choices=["auto", "hubspot", "salesforce", "generic"], default="auto")
    p_audit.add_argument("--input-format", choices=["auto", "csv", "json"], default="auto")
    p_audit.add_argument("--config", help="Path to crm-audit.json configuration file.")
    p_audit.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    p_audit.add_argument("--output", help="Write report to a file instead of stdout.")
    p_audit.add_argument("--zombie-threshold", type=float, default=None, help="Custom field fill-rate threshold (default: 0.05).")
    p_audit.add_argument("--fuzzy-threshold", type=float, default=None, help="Fuzzy contact duplicate similarity ratio (default: 0.88).")
    p_audit.add_argument("--max-examples", type=int, default=None, help="Max example rows per finding (default: 5).")
    p_audit.add_argument("--stale-days", type=int, default=None, help="Days without activity before open deals are flagged stale (default: 30).")
    p_audit.add_argument("--no-freemail", action="store_true", help="Skip personal freemail domain info findings.")
    p_audit.add_argument("--strict", action="store_true", help="Exit 1 on warnings as well as errors.")
    p_audit.add_argument("--min-score", type=int, default=None, help="Exit 1 if overall health score is below this threshold.")
    p_audit.set_defaults(func=_cmd_audit)

    # diff subcommand
    p_diff = sub.add_parser("diff", help="Compare two CRM exports for schema drift, renames, and fill-rate drops.")
    p_diff.add_argument("baseline", help="Path to baseline CSV/JSON export.")
    p_diff.add_argument("current", help="Path to current CSV/JSON export.")
    p_diff.add_argument("--config", help="Path to crm-audit.json configuration file.")
    p_diff.add_argument("--fill-drop-threshold", type=float, default=None, help="Fill-rate drop threshold (default: 0.20).")
    p_diff.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    p_diff.add_argument("--output", help="Write diff report to a file instead of stdout.")
    p_diff.add_argument("--strict", action="store_true", help="Exit 1 on warnings as well as errors.")
    p_diff.set_defaults(func=_cmd_diff)

    # init subcommand
    p_init = sub.add_parser("init", help="Generate a starter crm-audit.json configuration file.")
    p_init.add_argument("--output", default="crm-audit.json", help="Destination path (default: crm-audit.json).")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file.")
    p_init.set_defaults(func=_cmd_init)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_rules:
        _print_rules()
        return 0

    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
