"""Allow running with `python -m crm_export_audit`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
