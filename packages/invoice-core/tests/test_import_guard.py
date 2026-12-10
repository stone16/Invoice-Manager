"""Import guard tests ensuring invoice_core stays pure Python without web/DB/OCR deps."""

import ast
import subprocess
import sys
from pathlib import Path

FORBIDDEN_ROOT_MODULES = frozenset(
    {
        "fastapi",
        "sqlalchemy",
        "paddleocr",
        "paddle",
        "app",
        "pdf2image",
        "uvicorn",
        "alembic",
        "fitz",
        "pymupdf",
        "reportlab",
        "img2pdf",
    }
)


def _package_source_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "src" / "invoice_core"


def test_static_ast_forbids_backend_and_heavy_imports():
    """Every Python module in invoice_core must not import forbidden dependencies."""
    src_dir = _package_source_dir()
    py_files = sorted(src_dir.rglob("*.py"))
    assert py_files, f"No source files found under {src_dir}"

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in FORBIDDEN_ROOT_MODULES:
                        violations.append(f"{py_file.relative_to(src_dir)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root = node.module.split(".")[0]
                if root in FORBIDDEN_ROOT_MODULES:
                    violations.append(f"{py_file.relative_to(src_dir)}:{node.lineno}: from {node.module} import ...")

    assert not violations, "Forbidden imports found in invoice_core:\n" + "\n".join(violations)


def test_runtime_sys_modules_forbids_backend_and_heavy_imports():
    """Importing every invoice_core module in a clean interpreter loads no forbidden modules."""
    script = (
        "import importlib, json, pkgutil, sys\n"
        "import invoice_core\n"
        "loaded = ['invoice_core']\n"
        "for info in pkgutil.walk_packages(invoice_core.__path__, invoice_core.__name__ + '.'):\n"
        "    importlib.import_module(info.name)\n"
        "    loaded.append(info.name)\n"
        "forbidden = "
        + repr(sorted(FORBIDDEN_ROOT_MODULES))
        + "\n"
        "hits = sorted(m for m in sys.modules if m.split('.')[0] in forbidden)\n"
        "print(json.dumps({'loaded': loaded, 'hits': hits}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    result = json.loads(proc.stdout)
    assert "invoice_core.extract" in result["loaded"]
    assert "invoice_core.reconcile" in result["loaded"]
    assert "invoice_core.llm_json" in result["loaded"]
    assert "invoice_core.prompts" in result["loaded"]
    assert "invoice_core.parsers.pdf_text" in result["loaded"]
    assert "invoice_core.parsers.vision" in result["loaded"]
    assert "invoice_core.parsers.structured" in result["loaded"]
    assert "invoice_core.models" in result["loaded"]
    assert "invoice_core.checks" in result["loaded"]
    assert "invoice_core.checks.dedupe" in result["loaded"]
    assert "invoice_core.checks.buyer" in result["loaded"]
    assert "invoice_core.checks.anomalies" in result["loaded"]
    assert "invoice_core.checks.completeness" in result["loaded"]
    assert "invoice_core.export" in result["loaded"]
    assert "invoice_core.export.excel" in result["loaded"]
    assert "invoice_core.export.pdf" in result["loaded"]
    assert "invoice_core.export.layout" in result["loaded"]
    assert "invoice_core.cli" in result["loaded"]
    assert result["hits"] == [], f"Forbidden modules loaded at runtime: {result['hits']}"
