---
name: crm-export-audit
description: >-
  Run local, read-only CRM hygiene and schema-drift audits on HubSpot and
  Salesforce CSV or JSON exports with zero live API keys. Use when checking
  CRM exports for zombie custom fields, exact or fuzzy duplicate contacts and
  companies, pipeline-at-risk stale deals or missing next steps, lifecycle
  contradictions, picklist drift, or schema changes against a baseline export.
---

# CRM Export Audit — Local Read-Only RevOps Hygiene Auditor

Run `crm-export-audit` (or `python -m crm_export_audit`) on standard HubSpot or Salesforce CSV/JSON exports to generate an executive health scorecard, open pipeline-at-risk breakdown, score-recovery priorities, and schema-drift report without connecting to any live CRM API.

## Non-Negotiable Safety Rules

- **100% local and read-only:** Never request CRM API keys, OAuth tokens, or write access. Audit exported files in place without modifying the source CSV or JSON (enforced by `tests/test_local_readonly.py`).
- **No blind bulk merges:** Treat `CA002` fuzzy duplicate pairs, legal-suffix company variants, and `CA004` lifecycle contradictions as review candidates for RevOps sign-off, never automatic destructive edits.
- **Never expose raw PII in shared summaries:** When sharing audit summaries outside secure channels, use the aggregate counts, pipeline-at-risk totals, and field names rather than dumping full contact emails.

## Workflow

1. **Run a baseline health audit on an export:**
   ```bash
   crm-export-audit audit contacts.csv
   ```
   Or generate an Executive Markdown Scorecard with Pipeline-at-Risk and Fix-First score recovery:
   ```bash
   crm-export-audit audit contacts.csv --stale-days 30 --format markdown --output crm-health-scorecard.md
   ```

2. **Check for schema drift against a prior export:**
   ```bash
   crm-export-audit audit current_contacts.csv --baseline last_month_contacts.csv --format markdown --output drift-scorecard.md
   ```
   Or run a standalone schema diff:
   ```bash
   crm-export-audit diff last_month_contacts.csv current_contacts.csv --strict
   ```

3. **Apply team-specific lifecycle stages and required fields:**
   ```bash
   crm-export-audit init
   crm-export-audit audit contacts.csv --config crm-audit.json --min-score 80
   ```

4. **Triage findings using Fix-First recovery order:**
   - Fix `ERROR` findings first: exact duplicate emails (`CA002`), malformed emails (`CA003`), Closed Won deals with zero amount (`CA004`), impossible Close Date before Create Date (`CA007`), and dropped columns or sharp fill-rate drops (`CA008`).
   - Review `WARNING` findings next: zombie custom fields (`CA001`), legal-suffix/ALL-CAPS company variants and fuzzy contact duplicates (`CA002`), past-due or stale open deals and missing Next Steps (`CA004`), missing core fields (`CA005`), and picklist casing or country synonym drift (`CA006`).

## Proof of Done

- Audit finishes cleanly with exact record count, field count, 0-100 health score, Fix-First recovery points, open pipeline-at-risk summary (when deal columns exist), and rule-level recommendations.
- Zero source CRM export files were modified and zero external network calls were made.
