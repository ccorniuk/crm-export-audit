# Repository Guide (`crm-export-audit`)

`crm-export-audit` is a zero-dependency Python 3.10+ CLI that audits local HubSpot and Salesforce CSV/JSON exports for CRM hygiene issues and schema drift.

## Engineering Rules

- **Zero third-party dependencies:** Use Python standard library modules only inside `src/crm_export_audit/`.
- **100% local and read-only:** Never add network calls, CRM API clients, or mutating file writes against input exports.
- **Actionable RevOps output:** Every rule finding must include a concrete affected count, sample evidence, and a plain-English remediation step.

## Common Commands

- Install editable: `python -m pip install --no-deps -e .`
- Run test suite: `python -m unittest discover -s tests -v`
- Validate skills: `python -m skill_lint . --strict --min-score 100`

## Verification

Before committing, confirm unit tests pass, CLI smoke tests run cleanly (including stdin `-`), and `python -m skill_lint . --strict --min-score 100` exits `0`.
