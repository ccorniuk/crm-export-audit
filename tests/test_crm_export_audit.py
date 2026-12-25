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


class TestRegressionsAndEdgeCases(unittest.TestCase):
    def test_fault5_large_company_sub_blocking_catches_fuzzy_dup_and_reports_cap(self) -> None:
        # 600 contacts at one enterprise account with distinct names + 1 typo duplicate
        surnames = [
            "Adams", "Baker", "Clark", "Davis", "Evans", "Frank", "Green", "Hayes", "Irwin", "Jones",
            "Klein", "Lewis", "Mason", "Nolan", "Owens", "Perry", "Quinn", "Reed", "Scott", "Tyler",
            "Upton", "Vance", "Walsh", "Young", "Zeller", "Brooks", "Carter", "Diaz", "Foster", "Grant",
        ]
        firsts = [
            "Arthur", "Brenda", "Charles", "Diana", "Edward", "Fiona", "George", "Hannah", "Isaac", "Julia",
            "Kevin", "Laura", "Martin", "Nancy", "Oscar", "Paula", "Quentin", "Rachel", "Steven", "Tessa",
        ]
        rows = []
        idx = 0
        for s in surnames:
            for f in firsts:
                rows.append(
                    {
                        "First Name": f,
                        "Last Name": s,
                        "Email": f"c{idx}@enterprise.io",
                        "Company": "Enterprise Co",
                        "Company Domain Name": "enterprise.io",
                    }
                )
                idx += 1
        rows[0]["First Name"], rows[0]["Last Name"] = "Jonathan", "Mercer"
        rows[350]["First Name"], rows[350]["Last Name"] = "Jonathon", "Mercer"
        ds = ExportDataset("big.csv", "csv", "hubspot", list(rows[0].keys()), rows)
        report = run_audit(ds, today=dt.date(2026, 3, 1))
        fuzzy_findings = [f for f in report.findings if f.rule_id == "CA002" and "fuzzy" in f.message.lower()]
        self.assertTrue(fuzzy_findings, "Expected fuzzy dup inside 600-contact company to be caught")
        self.assertTrue(any("Jonathan Mercer" in ex for f in fuzzy_findings for ex in f.examples))
        self.assertTrue(all(f.affected_pct <= 100.0 for f in report.findings))

        # Pathological oversized cluster (>500 identical names) emits explicit INFO finding
        cap_rows = [
            {
                "First Name": "John",
                "Last Name": "Smith",
                "Email": f"js{i}@huge.io",
                "Company": "Huge Corp",
                "Company Domain Name": "huge.io",
            }
            for i in range(520)
        ]
        cap_ds = ExportDataset("cap.csv", "csv", "hubspot", list(cap_rows[0].keys()), cap_rows)
        cap_report = run_audit(cap_ds, today=dt.date(2026, 3, 1))
        info_skipped = [
            f for f in cap_report.findings if f.rule_id == "CA002" and f.severity == "INFO" and "skipped" in f.message.lower()
        ]
        self.assertEqual(len(info_skipped), 1)
        self.assertIn("520", info_skipped[0].message)

    def test_fault6_freemail_no_company_and_domain_col_fallback(self) -> None:
        # Freemail with empty company should be compared in freemail pool
        rows = [
            {"First Name": "Jonathan", "Last Name": "Smithson", "Email": "js1@gmail.com", "Company": ""},
            {"First Name": "Jonathan", "Last Name": "Smithson", "Email": "jon.smithson@gmail.com", "Company": ""},
        ]
        ds = ExportDataset("fm.csv", "csv", "generic", list(rows[0].keys()), rows)
        report = run_audit(ds, today=dt.date(2026, 3, 1))
        fm_hits = [f for f in report.findings if f.rule_id == "CA002" and "freemail" in f.message.lower()]
        self.assertEqual(len(fm_hits), 1)
        self.assertEqual(fm_hits[0].affected_count, 2)
        self.assertEqual(fm_hits[0].column, "First Name + Last Name")

        # Freemail email with corporate domain_col should still block by domain_col
        rows_dom = [
            {
                "First Name": "Claire",
                "Last Name": "Benson",
                "Full Name": "Claire Benson",
                "Email": "claire1@gmail.com",
                "Company": "",
                "Company Domain Name": "acme-corp.io",
            },
            {
                "First Name": "Claire",
                "Last Name": "Benson",
                "Full Name": "Claire Benson",
                "Email": "claire.b@outlook.com",
                "Company": "",
                "Company Domain Name": "acme-corp.io",
            },
        ]
        ds_dom = ExportDataset("dom.csv", "csv", "hubspot", list(rows_dom[0].keys()), rows_dom)
        rep_dom = run_audit(ds_dom, today=dt.date(2026, 3, 1))
        dom_hits = [f for f in rep_dom.findings if f.rule_id == "CA002" and "acme-corp.io" in " ".join(f.examples)]
        self.assertEqual(len(dom_hits), 1)
        # Uses First Name + Last Name when both columns exist, not Full Name
        self.assertEqual(dom_hits[0].column, "First Name + Last Name")

    def test_fault7_delimiters_and_unparsed_header_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tsv = Path(tmp) / "contacts.tsv"
            tsv.write_text("Email\tCompany\nbad-email\tAcme\nbad-email\tAcme\n", encoding="utf-8")
            ds_tsv = load_export(str(tsv))
            self.assertEqual(ds_tsv.delimiter, "\t")
            self.assertEqual(len(ds_tsv.headers), 2)
            rep_tsv = run_audit(ds_tsv)
            self.assertLess(rep_tsv.score, 90)

            semi = Path(tmp) / "contacts_semi.csv"
            semi.write_text("Email;Company\nbad-email;Acme\nbad-email;Acme\n", encoding="utf-8")
            ds_semi = load_export(str(semi))
            self.assertEqual(ds_semi.delimiter, ";")
            self.assertEqual(len(ds_semi.headers), 2)

            pipe = Path(tmp) / "contacts_pipe.txt"
            pipe.write_text("Email|Company\na@x.io|Acme\nb@y.io|Beta\n", encoding="utf-8")
            ds_pipe = load_export(str(pipe))
            self.assertEqual(ds_pipe.delimiter, "|")
            self.assertEqual(len(ds_pipe.headers), 2)

            # Quoted single-column header still containing unparsed semicolons emits CA008 WARNING
            bad_single = Path(tmp) / "single.csv"
            bad_single.write_text('"Email;Company"\n"a@x.io;Acme"\n', encoding="utf-8")
            ds_bad = load_export(str(bad_single))
            rep_bad = run_audit(ds_bad)
            self.assertTrue(
                any(f.rule_id == "CA008" and f.severity == "WARNING" and "unparsed" in f.message.lower() for f in rep_bad.findings)
            )

    def test_fault8_encodings_bom_stdin_and_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "cp1252.csv"
            cp.write_bytes("Email,Company\na@acme.io,Café — Inc.\n".encode("cp1252"))
            ds_cp = load_export(str(cp))
            self.assertEqual(ds_cp.rows[0]["Company"], "Café — Inc.")

            u16 = Path(tmp) / "utf16.csv"
            u16.write_bytes("Email,Company\na@acme.io,Acme\n".encode("utf-16"))
            ds_u16 = load_export(str(u16))
            self.assertEqual(ds_u16.rows[0]["Email"], "a@acme.io")

            u16_nobom = Path(tmp) / "utf16_nobom.csv"
            u16_nobom.write_bytes("Email,Company\na@acme.io,Acme\n".encode("utf-16-le"))
            ds_u16_nb = load_export(str(u16_nobom))
            self.assertEqual(ds_u16_nb.headers, ["Email", "Company"])
            self.assertEqual(len(ds_u16_nb.rows), 1)
            self.assertEqual(ds_u16_nb.rows[0]["Email"], "a@acme.io")

            cfg_bom = Path(tmp) / "bom.json"
            cfg_bom.write_text(json.dumps({"crm": "hubspot", "stale_open_days": 45}), encoding="utf-8-sig")
            cfg = AuditConfig.from_file(cfg_bom)
            self.assertEqual(cfg.crm, "hubspot")
            self.assertEqual(cfg.stale_open_days, 45)

            bad_cfg = Path(tmp) / "bad.json"
            bad_cfg.write_text(json.dumps({"fuzzy_threshold": "high"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                AuditConfig.from_file(bad_cfg)

            bad_bool = Path(tmp) / "bad_bool.json"
            bad_bool.write_text(json.dumps({"stale_open_days": True}), encoding="utf-8")
            with self.assertRaises(ValueError):
                AuditConfig.from_file(bad_bool)

        with patch("sys.stdin", io.StringIO("\ufeffEmail,Company\na@acme.io,Acme\n")):
            ds_stdin = load_export("-")
            self.assertEqual(ds_stdin.headers, ["Email", "Company"])

    def test_fault9_scale_aware_scoring(self) -> None:
        def _build_dups(n_unique: int, n_dups: int) -> ExportDataset:
            rows = [
                {
                    "Email": f"u{i}@co{i}.io",
                    "Company": f"Co{i}",
                    "Lifecycle Stage": "Lead",
                    "Contact Owner": "Alex",
                    "Lead Source": "Web",
                }
                for i in range(n_unique)
            ]
            for j in range(n_dups):
                rows.append(dict(rows[j % n_unique]))
            return ExportDataset("d.csv", "csv", "hubspot", list(rows[0].keys()), rows)

        rep_tiny = run_audit(_build_dups(5000, 1))  # 0.02%
        rep_mod = run_audit(_build_dups(950, 50))  # 5.0%
        rep_small = run_audit(_build_dups(4, 1))  # 20%
        rep_severe = run_audit(_build_dups(1000, 1000))  # 50%

        self.assertGreaterEqual(rep_tiny.dimension_scores["Deduplication"], 96)
        self.assertGreaterEqual(rep_tiny.score, 97)
        self.assertLessEqual(rep_mod.dimension_scores["Deduplication"], 75)
        self.assertLessEqual(rep_small.dimension_scores["Deduplication"], 25)
        self.assertEqual(rep_severe.dimension_scores["Deduplication"], 0)
        self.assertLessEqual(rep_severe.score, 65)
        self.assertIn(rep_severe.grade, {"D", "F"})
        self.assertGreater(rep_tiny.score, rep_mod.score)
        self.assertGreater(rep_mod.score, rep_severe.score)

    def test_fault10_dates_currency_and_company_suffixes(self) -> None:
        from crm_export_audit.rules import _normalize_company_name, _parse_date, _parse_number

        self.assertEqual(_parse_date("13/01/2026"), dt.date(2026, 1, 13))
        self.assertEqual(_parse_date("13-01-2026"), dt.date(2026, 1, 13))
        self.assertEqual(_parse_date("Sept 5, 2026"), dt.date(2026, 9, 5))
        self.assertIsNone(_parse_date("2026-02-30"))

        self.assertEqual(_parse_number("(500)"), -500.0)
        self.assertEqual(_parse_number("($500)"), -500.0)
        self.assertEqual(_parse_number("-$500"), -500.0)
        self.assertEqual(_parse_number("€12,50"), 12.5)
        self.assertEqual(_parse_number("€1.250,50"), 1250.5)
        self.assertIsNone(_parse_number("inf"))
        self.assertIsNone(_parse_number("NaN"))
        self.assertIsNone(_parse_number("$TBD"))
        self.assertIsNone(_parse_number("$50k"))

        self.assertEqual(_normalize_company_name("Global S.A."), "global")
        self.assertEqual(_normalize_company_name("Dutch B.V."), "dutch")
        self.assertEqual(_normalize_company_name("Swiss AG"), "swiss")
        self.assertEqual(_normalize_company_name("Alpha GmbH"), "alpha")
        self.assertEqual(_normalize_company_name("Acme L.L.C."), "acme")
        self.assertEqual(_normalize_company_name("Beta Pty Ltd"), "beta")
        self.assertEqual(_normalize_company_name("Gamma PLC"), "gamma")
        self.assertEqual(_normalize_company_name("Delta SAS"), "delta")
        self.assertEqual(_normalize_company_name("Epsilon SRL"), "epsilon")
        self.assertEqual(_normalize_company_name("Zeta NV"), "zeta")
        self.assertEqual(_normalize_company_name("Smith & Co."), "smith")
        self.assertEqual(_normalize_company_name("Alpha & Omega"), "alpha and omega")

        # CA007 catches impossible calendar date, currency-prefixed non-numeric, and STILL warns on mixed currency
        ds = ExportDataset(
            source="ca007.csv",
            file_format="csv",
            crm_dialect="salesforce",
            headers=["Created Date", "Close Date", "Amount"],
            rows=[
                {"Created Date": "2026-02-30", "Close Date": "2026-03-01", "Amount": "$TBD"},
                {"Created Date": "2026-01-10", "Close Date": "2026-02-01", "Amount": "$1,200"},
                {"Created Date": "2026-01-12", "Close Date": "2026-02-05", "Amount": "1500"},
            ],
        )
        rep = run_audit(ds)
        msgs = [f.message.lower() for f in rep.findings if f.rule_id == "CA007"]
        self.assertTrue(any("impossible calendar date" in m for m in msgs))
        self.assertTrue(any("non-numeric" in m for m in msgs))
        self.assertTrue(any("mixes currency-prefixed" in m for m in msgs))

    def test_critical_high_loader_rules_formatters_and_init_fixes(self) -> None:
        from crm_export_audit.rules import _is_custom_column, _is_valid_email

        # JSON whitespace-padded keys & extra wrapper keys (leads, accounts, companies, opportunities)
        for wrapper in ("leads", "accounts", "companies", "opportunities"):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / f"{wrapper}.json"
                p.write_text(json.dumps({wrapper: [{" Email ": "a@x.io", " Company ": "Acme"}]}), encoding="utf-8")
                ds = load_export(str(p))
                self.assertEqual(ds.rows[0]["Email"], "a@x.io")
                self.assertEqual(ds.rows[0]["Company"], "Acme")

        # Raw whitespace preserved for CA006 whitespace-drift detection + casing-only US/us NOT synonym drift
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ws.csv"
            p.write_text("Email,Lead Source,Country\na@x.io,Paid Search,US\nb@y.io, Paid Search ,us\n", encoding="utf-8")
            ds_ws = load_export(str(p))
            rep_ws = run_audit(ds_ws)
            self.assertTrue(
                any(f.rule_id == "CA006" and "casing/whitespace" in f.message for f in rep_ws.findings)
            )
            self.assertFalse(
                any(f.rule_id == "CA006" and "synonym" in f.message for f in rep_ws.findings)
            )

        # Duplicate headers & trailing-comma empty header detected
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dup_hdr.csv"
            p.write_text("Email,Company,Email,\na@x.io,Acme,b@x.io,\n", encoding="utf-8")
            ds_dup = load_export(str(p))
            self.assertEqual(ds_dup.duplicate_headers, ["Email"])
            self.assertEqual(ds_dup.empty_header_count, 1)
            rep_dup = run_audit(ds_dup)
            self.assertTrue(any("duplicate header" in f.message.lower() for f in rep_dup.findings))
            self.assertTrue(any("empty column header" in f.message.lower() for f in rep_dup.findings))

        # Missing configured required_fields emit CA005
        ds_req = ExportDataset("r.csv", "csv", "hubspot", ["Email"], [{"Email": "a@x.io"}])
        rep_req = run_audit(ds_req, config=AuditConfig(required_fields=["Email", "Missing Field"]))
        self.assertTrue(
            any(f.rule_id == "CA005" and f.column == "Missing Field" for f in rep_req.findings)
        )

        # CA004 normalized Closed - Won $0 and closed stage variants
        ds_pipe = ExportDataset(
            "p.csv",
            "csv",
            "salesforce",
            ["OpportunityId", "Name", "StageName", "Amount"],
            [
                {"OpportunityId": "1", "Name": "Acme Renewal", "StageName": "Closed - Won", "Amount": "0"},
                {"OpportunityId": "2", "Name": "Acme Renewa1", "StageName": "Closed_Won", "Amount": "$0"},
                {"OpportunityId": "3", "Name": "Beta Deal", "StageName": "Stage 6 - Lost", "Amount": "10000"},
                {"OpportunityId": "4", "Name": "Gamma Deal", "StageName": "Disqualified", "Amount": "5000"},
                {"OpportunityId": "5", "Name": "Delta Deal", "StageName": "Churned", "Amount": "2000"},
                {"OpportunityId": "6", "Name": "Epsilon Deal", "StageName": "Cancelled", "Amount": "1000"},
            ],
        )
        rep_pipe = run_audit(ds_pipe)
        self.assertTrue(any(f.rule_id == "CA004" and "Closed Won" in f.message and f.affected_count == 2 for f in rep_pipe.findings))
        self.assertIsNone(rep_pipe.pipeline_summary)  # none of those are open deals!
        # Opportunity "Name" column must NOT trigger contact fuzzy dedup
        self.assertFalse(any(f.rule_id == "CA002" and "fuzzy" in f.message.lower() for f in rep_pipe.findings))

        # CA008 exact floating-point boundary (1.0 - 0.8 >= 0.20 - 1e-9)
        base = ExportDataset("b.csv", "csv", "hubspot", ["Owner"], [{"Owner": "A"} for _ in range(5)])
        curr = ExportDataset("c.csv", "csv", "hubspot", ["Owner"], [{"Owner": "A"} for _ in range(4)] + [{"Owner": ""}])
        diff, _ = diff_schemas(base, curr, AuditConfig(fill_drop_threshold=0.20))
        self.assertEqual(len(diff.fill_rate_drops), 1)

        # 0-row empty export fails (never 100/A PASS exit 0)
        with tempfile.TemporaryDirectory() as tmp:
            empty_csv = Path(tmp) / "empty.csv"
            empty_csv.write_text("Email,Company\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["audit", str(empty_csv)])
            self.assertEqual(rc, 1)
            self.assertIn("FAIL", buf.getvalue())

        # _is_custom_column for HubSpot hs_* and Salesforce non-__c
        cfg = AuditConfig()
        self.assertFalse(_is_custom_column("hs_analytics_source", "hubspot", cfg))
        self.assertTrue(_is_custom_column("custom_tier", "hubspot", cfg))
        self.assertFalse(_is_custom_column("BillingCity", "salesforce", cfg))
        self.assertTrue(_is_custom_column("Score__c", "salesforce", cfg))

        # CA003 email regex
        self.assertTrue(_is_valid_email("o'brien@acme.com"))
        self.assertTrue(_is_valid_email("user@example.xn--p1ai"))
        self.assertFalse(_is_valid_email("bad..dot@acme.com"))
        self.assertFalse(_is_valid_email(".leading@acme.com"))
        self.assertFalse(_is_valid_email("trailing.@acme.com"))
        self.assertFalse(_is_valid_email("user@acme..com"))

        # Markdown escapes pipes and newlines in table cells
        ds_md = ExportDataset(
            "md.csv",
            "csv",
            "generic",
            ["Email", "Col|One\nTwo"],
            [{"Email": "bad|email\nhere", "Col|One\nTwo": "v"}],
        )
        md = format_markdown(run_audit(ds_md))
        self.assertIn("Col\\|One Two", md)
        self.assertIn("bad\\|email here", md)

        # init --output nested/dir/crm-audit.json creates parent directories
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "nested" / "sub" / "crm-audit.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["init", "--output", str(nested)])
            self.assertEqual(rc, 0)
            self.assertTrue(nested.exists())


if __name__ == "__main__":
    unittest.main()
