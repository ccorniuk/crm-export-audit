"""Comprehensive unit tests for crm-export-audit."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from crm_export_audit.cli import main
from crm_export_audit.formatters import format_json, format_markdown, format_text
from crm_export_audit.loader import detect_crm_dialect, load_export
from crm_export_audit.models import AuditConfig, ExportDataset
from crm_export_audit.rules import diff_schemas
from crm_export_audit.scorer import run_audit


class TestLoaderAndDialect(unittest.TestCase):
    def test_detect_hubspot_and_salesforce_dialects(self) -> None:
        self.assertEqual(
            detect_crm_dialect(["Record ID", "Email", "Lifecycle Stage", "Associated Company"]),
            "hubspot",
        )
        self.assertEqual(
            detect_crm_dialect(["LeadId", "Email", "IsConverted", "Custom_Score__c"]),
            "salesforce",
        )
        self.assertEqual(detect_crm_dialect(["id", "email", "notes"]), "generic")

    def test_load_hubspot_nested_json(self) -> None:
        payload = {
            "results": [
                {
                    "id": "101",
                    "properties": {
                        "email": "a@acme.io",
                        "lifecyclestage": "customer",
                        "company": "Acme",
                    },
                },
                {
                    "id": "102",
                    "properties": {
                        "email": "b@acme.io",
                        "lifecyclestage": "lead",
                        "company": "Acme",
                    },
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "hubspot.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            ds = load_export(str(p))
            self.assertEqual(ds.file_format, "json")
            self.assertEqual(ds.crm_dialect, "hubspot")
            self.assertEqual(len(ds.rows), 2)
            self.assertEqual(ds.rows[0]["email"], "a@acme.io")
            self.assertEqual(ds.rows[0]["id"], "101")

    def test_load_salesforce_json_strips_attributes(self) -> None:
        payload = {
            "records": [
                {
                    "attributes": {"type": "Lead"},
                    "LeadId": "00Q001",
                    "Email": "rep@beta.io",
                    "IsConverted": True,
                    "ConvertedAccountId": "",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sf.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            ds = load_export(str(p))
            self.assertEqual(ds.crm_dialect, "salesforce")
            self.assertNotIn("attributes", ds.headers)
            self.assertEqual(ds.rows[0]["IsConverted"], "true")

    def test_load_stdin_csv(self) -> None:
        csv_data = "Email,Company,Lifecycle Stage\nalice@acme.io,Acme,Customer\n"
        with patch("sys.stdin", io.StringIO(csv_data)):
            ds = load_export("-")
            self.assertEqual(ds.source, "<stdin>")
            self.assertEqual(ds.file_format, "csv")
            self.assertEqual(len(ds.rows), 1)


class TestAuditRules(unittest.TestCase):
    def test_clean_export_passes_with_high_score(self) -> None:
        ds = ExportDataset(
            source="clean.csv",
            file_format="csv",
            crm_dialect="hubspot",
            headers=[
                "Record ID",
                "First Name",
                "Last Name",
                "Email",
                "Company",
                "Company Domain Name",
                "Lifecycle Stage",
                "Lead Source",
                "Contact Owner",
                "Country",
                "Create Date",
            ],
            rows=[
                {
                    "Record ID": "1",
                    "First Name": "Alice",
                    "Last Name": "Ng",
                    "Email": "alice@acme.io",
                    "Company": "Acme",
                    "Company Domain Name": "acme.io",
                    "Lifecycle Stage": "Customer",
                    "Lead Source": "Paid Search",
                    "Contact Owner": "Alex",
                    "Country": "US",
                    "Create Date": "2026-01-10",
                },
                {
                    "Record ID": "2",
                    "First Name": "Ben",
                    "Last Name": "Ortiz",
                    "Email": "ben@beta.io",
                    "Company": "Beta",
                    "Company Domain Name": "beta.io",
                    "Lifecycle Stage": "Lead",
                    "Lead Source": "Organic Search",
                    "Contact Owner": "Jordan",
                    "Country": "CA",
                    "Create Date": "2026-01-12",
                },
            ],
        )
        report = run_audit(ds, today=dt.date(2026, 3, 1))
        self.assertEqual(report.verdict, "PASS")
        self.assertEqual(report.score, 100)
        self.assertEqual(report.grade, "A")
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.warning_count, 0)

    def test_dirty_export_catches_all_core_rules(self) -> None:
        rows = []
        # 25 rows so zombie custom field (1/25 = 4% < 5%) triggers reliably
        for i in range(25):
            rows.append(
                {
                    "Record ID": str(i + 1),
                    "First Name": f"User{i}",
                    "Last Name": f"Test{i}",
                    "Email": f"user{i}@company{i}.io",
                    "Company": f"Company {i}",
                    "Company Domain Name": f"company{i}.io",
                    "Lifecycle Stage": "Lead",
                    "Lead Status": "New",
                    "Lead Source": "Paid Search",
                    "Contact Owner": "Alex",
                    "Country": "US",
                    "Create Date": "2026-01-10",
                    "Close Date": "2026-04-01",
                    "Deal Stage": "Discovery",
                    "Amount": "10000",
                    "Legacy_Tag__c": "old" if i == 0 else "",
                    "Empty_Custom__c": "",
                }
            )
        # Inject exact email dup, alias dup, fuzzy dup, domain mismatch, bad email, role email,
        # unmapped lifecycle, closed won $0, past due open deal, contradictory customer,
        # picklist drift, country synonym drift, mixed date format, impossible date order, currency mix
        rows[1]["Email"] = rows[0]["Email"]
        rows[2]["Email"] = "j.smith+promo@gmail.com"
        rows[3]["Email"] = "jsmith@gmail.com"
        rows[4]["First Name"] = "Jonathan"
        rows[4]["Last Name"] = "Mercer"
        rows[4]["Email"] = "jmercer@shared.io"
        rows[4]["Company"] = "Shared Co"
        rows[4]["Company Domain Name"] = "shared.io"
        rows[5]["First Name"] = "Jonathon"
        rows[5]["Last Name"] = "Mercer"
        rows[5]["Email"] = "jon.mercer@shared.io"
        rows[5]["Company"] = "Shared LLC"
        rows[5]["Company Domain Name"] = "https://www.shared.io"
        rows[6]["Email"] = "not-an-email"
        rows[7]["Email"] = "info@company7.io"
        rows[8]["Lifecycle Stage"] = "Mystery Stage"
        rows[9]["Deal Stage"] = "Closed Won"
        rows[9]["Amount"] = "0"
        rows[10]["Close Date"] = "2025-12-01"  # past due open deal AND before create date
        rows[11]["Lifecycle Stage"] = "Customer"
        rows[11]["Lead Status"] = "New"
        rows[11]["Company"] = ""
        rows[12]["Lead Source"] = "paid search"
        rows[13]["Country"] = "USA"
        rows[14]["Create Date"] = "01/15/2026"
        rows[15]["Amount"] = "$12,500"

        ds = ExportDataset(
            source="dirty.csv",
            file_format="csv",
            crm_dialect="salesforce",
            headers=list(rows[0].keys()),
            rows=rows,
        )
        report = run_audit(ds, today=dt.date(2026, 3, 1))
        rule_ids = {f.rule_id for f in report.findings}
        for expected in ("CA001", "CA002", "CA003", "CA004", "CA006", "CA007"):
            self.assertIn(expected, rule_ids, f"Expected {expected} to trigger")
        self.assertEqual(report.verdict, "FAIL")
        self.assertLess(report.score, 80)

    def test_schema_diff_detects_drops_renames_type_shifts_and_fill_drops(self) -> None:
        base = ExportDataset(
            source="base.csv",
            file_format="csv",
            crm_dialect="hubspot",
            headers=["Email", "Lead Source", "Amount", "Owner"],
            rows=[
                {"Email": "a@x.io", "Lead Source": "Paid", "Amount": "1000", "Owner": "Alex"},
                {"Email": "b@x.io", "Lead Source": "Organic", "Amount": "2000", "Owner": "Alex"},
                {"Email": "c@x.io", "Lead Source": "Referral", "Amount": "3000", "Owner": "Alex"},
                {"Email": "d@x.io", "Lead Source": "Paid", "Amount": "4000", "Owner": "Alex"},
            ],
        )
        curr = ExportDataset(
            source="curr.csv",
            file_format="csv",
            crm_dialect="hubspot",
            headers=["Email", "Lead_Source_v2", "Amount", "Owner", "New_Field__c"],
            rows=[
                {"Email": "a@x.io", "Lead_Source_v2": "Paid", "Amount": "TBD", "Owner": "", "New_Field__c": "x"},
                {"Email": "b@x.io", "Lead_Source_v2": "Organic", "Amount": "N/A", "Owner": "", "New_Field__c": "y"},
                {"Email": "c@x.io", "Lead_Source_v2": "Referral", "Amount": "pending", "Owner": "", "New_Field__c": "z"},
                {"Email": "d@x.io", "Lead_Source_v2": "Paid", "Amount": "quote", "Owner": "Alex", "New_Field__c": "w"},
            ],
        )
        diff, findings = diff_schemas(base, curr, AuditConfig())
        self.assertIn("Lead Source", diff.dropped_columns)
        self.assertIn("New_Field__c", diff.added_columns)
        self.assertTrue(any(a == "Lead Source" and b == "Lead_Source_v2" for a, b, _ in diff.likely_renames))
        self.assertTrue(any(col == "Amount" and old == "numeric" and new == "string" for col, old, new in diff.type_shifts))
        self.assertTrue(any(col == "Owner" for col, _, _ in diff.fill_rate_drops))
        self.assertTrue(all(f.rule_id == "CA008" for f in findings))


class TestFormattersAndCLI(unittest.TestCase):
    def test_formatters_and_cli_exit_codes(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        clean_csv = repo_root / "examples" / "hubspot_baseline_clean.csv"
        dirty_csv = repo_root / "examples" / "hubspot_contacts_sample.csv"

        # Clean export exits 0
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["audit", str(clean_csv), "--strict"])
        self.assertEqual(rc, 0)
        self.assertIn("PASS", buf.getvalue())

        # Dirty export exits 1 and outputs valid JSON
        buf_json = io.StringIO()
        with redirect_stdout(buf_json):
            rc_dirty = main(["audit", str(dirty_csv), "--format", "json"])
        self.assertEqual(rc_dirty, 1)
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["verdict"], "FAIL")
        self.assertGreater(parsed["summary"]["errors"], 0)

        # Markdown scorecard output
        buf_md = io.StringIO()
        with redirect_stdout(buf_md):
            main(["audit", str(dirty_csv), "--baseline", str(clean_csv), "--format", "markdown"])
        md_out = buf_md.getvalue()
        self.assertIn("# CRM Export Health Scorecard", md_out)
        self.assertIn("## Dimension Scorecard", md_out)
        self.assertIn("## Open Pipeline & Revenue at Risk", md_out)
        self.assertIn("## Schema Drift Summary", md_out)
        self.assertIn("Potential Recovery", md_out)

        # Standalone diff command
        buf_diff = io.StringIO()
        with redirect_stdout(buf_diff):
            rc_diff = main(["diff", str(clean_csv), str(dirty_csv)])
        self.assertEqual(rc_diff, 0)  # only additions, no dropped columns or fill drops
        self.assertIn("crm-export-audit schema diff", buf_diff.getvalue())

        # Init command writes valid JSON
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "crm-audit.json"
            buf_init = io.StringIO()
            with redirect_stdout(buf_init):
                rc_init = main(["init", "--output", str(cfg_path)])
            self.assertEqual(rc_init, 0)
            loaded = AuditConfig.from_file(cfg_path)
            self.assertEqual(loaded.crm, "auto")

        # --list-rules exits 0
        buf_rules = io.StringIO()
        with redirect_stdout(buf_rules):
            rc_rules = main(["--list-rules"])
        self.assertEqual(rc_rules, 0)
        self.assertIn("CA001", buf_rules.getvalue())
        self.assertIn("CA008", buf_rules.getvalue())

    def test_company_suffix_dedupe_stale_deals_and_pipeline_at_risk(self) -> None:
        ds = ExportDataset(
            source="pipeline.csv",
            file_format="csv",
            crm_dialect="salesforce",
            headers=[
                "OpportunityId",
                "Company",
                "StageName",
                "Amount",
                "CloseDate",
                "LastActivityDate",
                "NextStep",
            ],
            rows=[
                {
                    "OpportunityId": "006-1",
                    "Company": "Acme Corp, Inc.",
                    "StageName": "Proposal",
                    "Amount": "40000",
                    "CloseDate": "2026-04-15",
                    "LastActivityDate": "2026-01-01",  # stale > 30d
                    "NextStep": "",  # missing next step
                },
                {
                    "OpportunityId": "006-2",
                    "Company": "ACME CORP",
                    "StageName": "Discovery",
                    "Amount": "20000",
                    "CloseDate": "2026-02-01",  # past due
                    "LastActivityDate": "2026-02-25",
                    "NextStep": "Exec intro",
                },
                {
                    "OpportunityId": "006-3",
                    "Company": "Clean Co LLC",
                    "StageName": "Negotiation",
                    "Amount": "30000",
                    "CloseDate": "2026-05-01",
                    "LastActivityDate": "2026-02-28",
                    "NextStep": "Redline MSA",
                },
            ],
        )
        report = run_audit(ds, today=dt.date(2026, 3, 1))
        self.assertIsNotNone(report.pipeline_summary)
        ps = report.pipeline_summary
        assert ps is not None
        self.assertEqual(ps.open_deals, 3)
        self.assertEqual(ps.open_pipeline_value, 90000.0)
        # Deals 1 ($40k, stale + missing next step) and 2 ($20k, past due) = $60k at risk without double counting
        self.assertEqual(ps.at_risk_deals, 2)
        self.assertEqual(ps.at_risk_value, 60000.0)
        self.assertEqual(ps.stale_deals, 1)
        self.assertEqual(ps.past_due_deals, 1)
        self.assertEqual(ps.missing_next_step_deals, 1)
        # Legal suffix + ALL-CAPS company variant caught under CA002
        self.assertTrue(any(f.rule_id == "CA002" and "legal suffix" in f.message for f in report.findings))
        # Score recovery dictionary populated
        self.assertGreater(sum(report.score_recovery.values()), 0)


if __name__ == "__main__":
    unittest.main()
