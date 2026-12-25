# crm-export-audit

**A 100% local, read-only CRM hygiene and schema-drift auditor for standard HubSpot and Salesforce CSV and JSON exports.**

Zero live CRM API keys. Zero external Python packages. Runs offline in milliseconds on typical exports (seconds on 50,000+ rows) and turns raw exports into an executive health scorecard, open pipeline-at-risk summary, and prioritized fix list for Marketing Ops and RevOps teams.

---

## Why Exports Instead of HubSpot or Salesforce Built-Ins?

If you already pay for HubSpot Operations Hub Professional or Salesforce Data Cloud inside an active portal, use them for live deduplication and in-portal formatting workflows.

`crm-export-audit` covers four operational gaps those built-in tools leave open:

1. **Zero security-review friction:** Consultants, fractional RevOps leads, and pre-migration audits rarely get immediate OAuth write access to production portals. Standard CSV/JSON exports audit cleanly offline in seconds.
2. **Quantified pipeline at risk and fix-first priorities:** A raw list of errors rarely gets prioritized in a QBR. This tool breaks down open pipeline by stage, quantifies how many open dollars sit on past-due close dates, stale activity, or missing Next Steps, and ranks which cleanup category recovers the most health score points first.
3. **Cross-export schema drift diffing (`diff` / `--baseline`):** Catches dropped columns, likely unannounced field renames, inferred data-type shifts, and `>= 20%` fill-rate drops between two exports before BI dashboards or syncs break.
4. **Portable across CRMs and AI agents:** One zero-dependency CLI works identically on HubSpot exports (CSV and nested `{ "results": [{"properties": ...}] }` JSON), Salesforce exports (CSV and `{ "records": [...] }` JSON), stdin pipelines, and AI agent workflows.

---

## Enforced Offline & Read-Only Guarantee

"Read-only" is tested in CI rather than just promised in prose. Run:

```bash
python -m unittest tests/test_local_readonly.py -v
```

That dedicated test suite AST-scans every module under `src/crm_export_audit/` to fail the build if any HTTP, socket, or CRM SDK library (`urllib.request`, `http.client`, `socket`, `requests`, `httpx`, `hubspot`, `simple_salesforce`) is imported, verifies core engine modules never invoke filesystem write methods, and confirms input CSV bytes have identical SHA-256 hashes before and after an audit.

---

## Installation

Requires **Python 3.10+** (zero third-party dependencies).

```bash
pip install git+https://github.com/ccorniuk/crm-export-audit.git
```

> **Windows tip:** If your Python `Scripts` folder is not on `PATH`, run `python -m crm_export_audit` instead of `crm-export-audit`.

---

## Quickstart

```bash
# Audit a HubSpot or Salesforce CSV/JSON export
crm-export-audit audit examples/hubspot_contacts_sample.csv

# Generate an Executive Markdown Health Scorecard (includes Open Pipeline & Fix-First Recovery)
crm-export-audit audit examples/hubspot_contacts_sample.csv --stale-days 30 --format markdown --output scorecard.md

# Audit against a prior baseline export to catch schema drift and fill-rate drops
crm-export-audit audit current.csv --baseline baseline.csv --format markdown --output drift-scorecard.md

# Run a standalone schema diff between two exports
crm-export-audit diff examples/hubspot_baseline_clean.csv examples/hubspot_contacts_sample.csv

# Read from stdin in automated pipelines (non-TTY)
cat examples/hubspot_contacts_sample.csv | crm-export-audit audit - --format json

# Create a customizable crm-audit.json (allowed stages, required fields, thresholds)
crm-export-audit init

# Gate CI or scheduled checks with a minimum health score
crm-export-audit audit contacts.csv --config crm-audit.json --min-score 85 --strict

# List all built-in rules
crm-export-audit --list-rules
```

---

## Example Output

```text
crm-export-audit health scorecard
====================================================================
Source          : examples/hubspot_contacts_sample.csv (CSV, dialect: hubspot)
Records / Fields: 8 rows | 19 columns
Verdict         : FAIL  |  Health Score: 55/100 (Grade F)
Dimensions      : Schema Hygiene: 93 | Deduplication: 64 | Lifecycle & Pipeline: 43 | Completeness & Standardization: 19
Fix First       : Completeness & Standardization (+20 pts), Lifecycle & Pipeline (+14 pts), Deduplication (+9 pts)
Open Pipeline   : 2 deal(s) totaling $33,500 | At-Risk: 2 deal(s) ($33,500)
  - Qualification          1 deal(s)   $18,500
  - Discovery              1 deal(s)   $15,000
--------------------------------------------------------------------
[ERR ] CA002 [Email]: 1 exact duplicate email(s) affecting 1 extra row(s).
       Examples: elena.vance@acme.io (2 rows)
       -> Merge duplicate contact records using email as the primary deduplication key.
[ERR ] CA003 [Email]: 1 malformed email address(es) will bounce or break enrichment.
       Examples: bad-email-format
       -> Quarantine or fix malformed emails before syncing to email automation tools.
[ERR ] CA004 [Amount]: 1 Closed Won record(s) have a missing or <= 0 Amount.
       Examples: row 3 (1002)
       -> Require a positive Amount on Closed Won deals so revenue attribution and ARR reports stay accurate.
[ERR ] CA007 [Create Date / Close Date]: 1 record(s) have a Close Date earlier than their Create Date.
       Examples: row 4 (create 2026-01-15 > close 2026-01-01)
       -> Fix backdated Close Dates or import timestamps so sales cycle duration metrics stay valid.
[WARN] CA002 [Company]: 1 company name variant group(s) differ only by legal suffix, punctuation, or casing.
       Examples: 'ACME CORP, INC.' / 'Acme Corp'
       -> Normalize legal suffixes (Inc, LLC, Corp) and ALL-CAPS spellings so account roll-ups stay unified.
[WARN] CA004 [Next Step]: 1 open deal(s) are missing a documented Next Step.
       Examples: row 4 (1003)
       -> Require a concrete Next Step on all active opportunities before forecasting commit.
--------------------------------------------------------------------
Summary: 4 error(s), 17 warning(s), 1 info
```

---

## Built-In Audit Rules

| Rule | Severity | Category | What It Checks |
| :--- | :--- | :--- | :--- |
| `CA001` | `WARN` / `INFO` | Schema Hygiene | 100% empty columns, low-fill zombie custom fields (`< 5%`), single-value constant columns |
| `CA002` | `ERR` / `WARN` | Deduplication | Exact duplicate emails, Gmail/alias duplicates, duplicate company domains, legal-suffix/ALL-CAPS company variants (`Inc`/`LLC`/`Corp`), fuzzy contact matches |
| `CA003` | `ERR` / `WARN` | Contact Hygiene | Malformed email syntax, role-based inboxes (`info@`, `sales@`), personal freemail domains |
| `CA004` | `ERR` / `WARN` | Lifecycle & Pipeline | Unmapped stages, Closed Won `$0` amounts, past-due close dates, stale open deals (`> 30d`), missing Next Step, stage contradictions, orphaned customers |
| `CA005` | `WARN` | Completeness | Core fields (`Email`, `Lifecycle Stage`, `Owner`, `Company`, `Lead Source`) below target fill rate |
| `CA006` | `WARN` | Standardization | Picklist casing/whitespace drift and country synonym fragmentation (`US` / `USA` / `United States`) |
| `CA007` | `WARN` / `ERR` | Data Types & Dates | Mixed date formats, `Close Date` before `Create Date`, non-numeric or mixed currency values |
| `CA008` | `ERR` / `WARN` | Schema Drift | Added, dropped, or likely renamed columns, inferred type shifts, and fill-rate drops vs. baseline |

---

## Using With AI Agents (Antigravity, Claude Code, Codex)

Built on the 3-layer cross-agent pattern (validated in CI with [`skill-lint`](https://github.com/ccorniuk/skill-lint)):

1. **Deterministic Core (`src/crm_export_audit/`):** Runs offline in any terminal or scheduled RevOps workflow with zero API keys.
2. **Portable Skill (`skills/crm-export-audit/SKILL.md`):** Drop into `~/.gemini/config/skills/`, `~/.claude/skills/`, `~/.codex/skills/`, or `~/.agents/skills/`.
3. **Thin Repo Adapters (`AGENTS.md`, `CLAUDE.md`):** Short pointers to one canonical source of truth.

---

## License

MIT License. Copyright (c) 2026 Cameron Corniuk.
