import json
import shutil
import subprocess
import sysconfig

import pytest

from test_structured import XML, archive


@pytest.fixture
def cli():
    command = shutil.which("invoice-cli", path=sysconfig.get_path("scripts"))
    assert command, "install invoice-core before running the tests"
    return command


def run_cli(cli, *args):
    return subprocess.run([cli, "batch", *map(str, args)], capture_output=True, text=True)


@pytest.mark.parametrize("json_mode", [False, True])
def test_cli_stdout_and_stderr_only_report_aggregates(cli, tmp_path, json_mode):
    inputs = tmp_path / "private-input"
    inputs.mkdir()
    confidential = ("SECRET_NAME", "SECRET_TAX", "SECRET_FILE", "0" * 19 + "1", "18.00")
    xml = XML.replace(b"Synthetic seller", b"SECRET_NAME").replace(b"FAKE-ID", b"SECRET_TAX")
    other = XML.replace(b"00001", b"00009").replace(b"-18.00", b"58.25")
    original = "SECRET_FILE.xml"
    (inputs / original).write_bytes(xml)
    (inputs / "copies.zip").write_bytes(archive([
        ("exact.xml", xml),
        ("copy.xml", xml.replace(b"-18.00", b"-19.99")),
        ("second.xml", other),
        ("bad-print.pdf", b"Invalid synthetic PDF beginning SECRET_FILE"),
    ]))
    invalid = tmp_path / "SECRET_FILE.zip"
    invalid.write_bytes(archive([("../placeholder.txt", b"nothing")]))
    out = tmp_path / "report"
    result = run_cli(cli, inputs, invalid, "--out", out, *(["--summary-json"] if json_mode else []))
    assert result.returncode == 2
    assert result.stderr == ""
    for token in (*confidential, str(inputs), str(invalid)):
        assert token not in result.stdout
    for code in ("DUP_FILE", "DUP_NUMBER", "INVALID_INPUT", "PRINT_RENDER_FAILED", "PRINT_UNAVAILABLE"):
        assert code in result.stdout
    if json_mode:
        assert json.loads(result.stdout)["invoices"] == 3
    assert list(out.glob("*.pdf")) == []
    report = (out / "报告.json").read_text(encoding="utf-8")
    assert original in report and "SECRET_NAME" in report
    assert json.loads(report)["rejected_inputs"] == [str(invalid)]

    for args in [
        (tmp_path / "SECRET_FILE", "--out", tmp_path / "failure"),
        (inputs, "--out", out),
        (inputs, "--out", tmp_path / "unused", "--layout", "SECRET_FILE"),
    ]:
        failed = run_cli(cli, *args)
        assert failed.returncode == 1
        assert failed.stdout == ""
        assert failed.stderr.startswith("invoice-cli: ")
        assert all(token not in failed.stderr for token in confidential)


def test_xml_only_retains_original_without_fabricating_pdf(cli, tmp_path):
    path = tmp_path / "invoice.xml"
    path.write_bytes(XML)
    out = tmp_path / "report"
    result = run_cli(cli, path, "--out", out, "--summary-json")
    assert result.returncode == 0
    assert "PRINT_UNAVAILABLE" in result.stdout
    assert not list(out.glob("*.pdf"))
    assert next((out / "归档").rglob("*.xml")).read_bytes() == XML


def test_invalid_archive_contributes_no_invoices(cli, tmp_path):
    path = tmp_path / "collection.zip"
    path.write_bytes(archive([("invoice.xml", XML), ("nested.zip", b"invalid")]))
    out = tmp_path / "report"
    result = run_cli(cli, path, "--out", out, "--summary-json")
    assert result.returncode == 2
    assert json.loads(result.stdout)["invoices"] == 0
    assert not (out / "归档").exists()


def test_preflight_failure_leaves_no_output_or_parent_directories(cli, tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "invoice.xml").write_bytes(XML)
    rules = tmp_path / "SECRET-rules.json"
    rules.write_text('{"invalid": ["SECRET"]}', encoding="utf-8")
    cases = [
        ([tmp_path / "SECRET-input"], tmp_path / "missing-parent"),
        ([inputs], inputs / "nested-parent"),
        ([inputs, "--rules", rules], tmp_path / "rules-parent"),
    ]
    for args, parent in cases:
        result = run_cli(cli, *args, "--out", parent / "output", "--summary-json")
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == "invoice-cli: RUN_FAILED\n"
        assert not parent.exists()
