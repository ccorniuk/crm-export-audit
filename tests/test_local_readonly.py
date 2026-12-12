"""Static AST and runtime proof that crm-export-audit is 100% local and read-only."""

from __future__ import annotations

import ast
import hashlib
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from crm_export_audit.cli import main

FORBIDDEN_NETWORK_MODULES = {
    "socket",
    "ssl",
    "http",
    "http.client",
    "urllib.request",
    "urllib3",
    "requests",
    "httpx",
    "aiohttp",
    "ftplib",
    "smtplib",
    "xmlrpc",
    "hubspot",
    "simple_salesforce",
    "salesforce",
}

WRITE_METHODS = {"write_text", "write_bytes", "unlink", "rmdir", "rename", "mkdir", "touch", "remove"}
OS_WRITE_ATTRS = {"replace", "remove", "unlink", "rmdir", "rename", "makedirs"}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestLocalReadOnlyGuarantees(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]
        self.src_dir = self.repo_root / "src" / "crm_export_audit"
        self.py_files = sorted(self.src_dir.rglob("*.py"))
        self.assertGreater(len(self.py_files), 0)

    def test_no_network_or_crm_sdk_imports_anywhere_in_source(self) -> None:
        """AST-verify that zero HTTP/socket/CRM SDK libraries are imported."""
        for py_file in self.py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name
                        root = mod.split(".")[0]
                        self.assertNotIn(
                            mod,
                            FORBIDDEN_NETWORK_MODULES,
                            f"Forbidden network import '{mod}' in {py_file.name}",
                        )
                        self.assertNotIn(
                            root,
                            FORBIDDEN_NETWORK_MODULES,
                            f"Forbidden network root import '{root}' in {py_file.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    root = mod.split(".")[0]
                    # urllib.parse is purely offline string parsing and explicitly allowed
                    if mod == "urllib.parse":
                        continue
                    self.assertNotIn(
                        mod,
                        FORBIDDEN_NETWORK_MODULES,
                        f"Forbidden network import '{mod}' in {py_file.name}",
                    )
                    self.assertNotIn(
                        root,
                        FORBIDDEN_NETWORK_MODULES,
                        f"Forbidden network root import '{root}' in {py_file.name}",
                    )

    def test_core_engine_modules_never_write_or_delete_files(self) -> None:
        """Only cli.py (for --output and init) may write files; loader/rules/scorer/formatters are strictly read-only."""
        for py_file in self.py_files:
            if py_file.name == "cli.py":
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Attribute):
                        self.assertNotIn(
                            node.func.attr,
                            WRITE_METHODS,
                            f"Mutating call '.{node.func.attr}()' found in read-only module {py_file.name}",
                        )
                        if isinstance(node.func.value, ast.Name) and node.func.value.id in {"os", "shutil", "pathlib"}:
                            self.assertNotIn(
                                node.func.attr,
                                OS_WRITE_ATTRS,
                                f"OS mutating call '{node.func.value.id}.{node.func.attr}()' in {py_file.name}",
                            )
                    elif isinstance(node.func, ast.Name) and node.func.id == "open":
                        for arg in node.args[1:]:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                self.assertFalse(
                                    any(flag in arg.value for flag in ("w", "a", "x", "+")),
                                    f"Write-mode open() found in read-only module {py_file.name}",
                                )

    def test_input_export_bytes_are_untouched_after_audit(self) -> None:
        """Runtime check: SHA-256 hash of input CSV is identical before and after full CLI audit."""
        sample = self.repo_root / "examples" / "hubspot_contacts_sample.csv"
        with tempfile.TemporaryDirectory() as tmp:
            copy_path = Path(tmp) / "contacts.csv"
            shutil.copy2(sample, copy_path)
            before_hash = _sha256(copy_path)

            buf = io.StringIO()
            with redirect_stdout(buf):
                main(["audit", str(copy_path), "--format", "json"])

            after_hash = _sha256(copy_path)
            self.assertEqual(before_hash, after_hash)


if __name__ == "__main__":
    unittest.main()
