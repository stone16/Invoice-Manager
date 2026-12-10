#!/usr/bin/env python3
"""Exercise the installed invoice-cli with synthetic files and inspect local outputs."""

import argparse
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sysconfig
import time
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from xml.etree.ElementTree import Element, SubElement, tostring

from openpyxl import load_workbook
import pypdfium2 as pdfium

from smoke_local_e2e import (
    EXPECTED_CORE_FIELDS,
    IN_PROGRESS_STATUSES,
    _build_http_opener,
    _encode_multipart_file,
    _http_request,
    SYNTH_INVOICE_NUMBER,
    build_synthetic_invoice_lines,
    build_synthetic_invoice_pdf,
)


def zip_payload(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as zipped:
        for name, data in entries:
            zipped.writestr(name, data)
    return buffer.getvalue()


def synthetic_xml(**overrides):
    values = EXPECTED_CORE_FIELDS | overrides
    root = Element("Einvoice")
    header = SubElement(root, "Header")
    SubElement(header, "EIid").text = values["invoice_number"]
    body = SubElement(root, "EinvoiceData")
    for section, mapping in (
        ("BasicInformation", {
            "IssueTime": "issue_date", "TotalAmWithoutTax": "amount",
            "TotalTaxAm": "tax_amount", "TotalTax-includedAmount": "total_with_tax",
        }),
        ("BuyerInformation", {"BuyerName": "buyer_name", "BuyerIdNum": "buyer_tax_id"}),
        ("SellerInformation", {"SellerName": "seller_name", "SellerIdNum": "seller_tax_id"}),
        ("ItemInformation", {"ItemName": "item_name", "TaxRate": "tax_rate"}),
    ):
        node = SubElement(body, section)
        for tag, field in mapping.items():
            SubElement(node, tag).text = values[field]
    return tostring(root, encoding="utf-8")


def synthetic_ofd(xml):
    return zip_payload([
        ("OFD.xml", b'<OFD xmlns="urn:synthetic:ofd"><DocBody><DocRoot>Doc/Document.xml</DocRoot></DocBody></OFD>'),
        ("Doc/Document.xml", b"<Document><Attachments>Attachments.xml</Attachments></Document>"),
        ("Doc/Attachments.xml", b"<Attachments><Attachment><FileLoc>invoice.xml</FileLoc></Attachment></Attachments>"),
        ("Doc/invoice.xml", xml),
    ])


def run_smoke(root):
    command = shutil.which("invoice-cli", path=sysconfig.get_path("scripts"))
    if not command:
        raise RuntimeError("Install invoice-core into the smoke script's Python environment first")

    source = root / "inputs"
    source.mkdir()
    marker = "SYNTHETIC-PRIVATE-FILENAME"
    for index in range(1, 6):
        lines = [
            line.replace(SYNTH_INVOICE_NUMBER, f"{index:020d}").replace("1,060.00", f"1,06{index}.00")
            for line in build_synthetic_invoice_lines()
        ]
        (source / f"{marker}-{index}.pdf").write_bytes(build_synthetic_invoice_pdf(lines))
    xml = synthetic_xml(amount="1002.00", tax_amount="59.00", total_with_tax="1061.00")
    (source / "collection.zip").write_bytes(zip_payload([
        ("invoice.xml", xml),
        ("invoice.ofd", synthetic_ofd(xml)),
        ("notes.txt", b"irrelevant"),
    ]))

    checked = {}
    for layout in range(1, 5):
        out = root / f"layout-{layout}"
        result = subprocess.run([
            command, "batch", str(source), "--out", str(out),
            "--layout", f"{layout}up", "--max-pages-per-file", "1", "--summary-json",
        ], capture_output=True, text=True)
        assert result.returncode == 0, (result.returncode, result.stderr)
        assert result.stderr == ""
        summary = json.loads(result.stdout)
        assert (summary["invoices"], summary["files"], summary["total_with_tax"]) == (5, 7, "5315.00")
        private = [
            marker, SYNTH_INVOICE_NUMBER, EXPECTED_CORE_FIELDS["seller_name"],
            EXPECTED_CORE_FIELDS["seller_tax_id"], "1061.00",
        ]
        for value in private:
            assert value not in result.stdout and json.dumps(value, ensure_ascii=True)[1:-1] not in result.stdout
        files = sorted((out / "归档").rglob("*.*"))
        assert len(files) == 7 and all(f.name[:2].isdigit() for f in files)
        for fmt in ("pdf", "ofd", "xml"):
            assert any(f.name.startswith("01_云服务与软件订阅_1061.00_") and f.suffix == f".{fmt}" for f in files)
        workbook = load_workbook(out / "报销单.xlsx")
        try:
            assert workbook.sheetnames == ["汇总", "明细", "问题清单"]
            detail = workbook["明细"]
            assert detail["G2"].value == SYNTH_INVOICE_NUMBER
            assert detail["Q2"].value == "OFD/PDF/XML"
            assert [detail[f"{col}2"].value for col in ("I", "J", "K")] == [1002, 59, 1061]
            assert [detail.cell(i, 1).value for i in range(2, 7)] == list(range(1, 6))
        finally:
            workbook.close()
        volumes = sorted(out.glob("打印_*.pdf"))
        assert len(volumes) == (5 + layout - 1) // layout
        for volume in volumes:
            with pdfium.PdfDocument(volume) as pdf:
                assert len(pdf) == 1
                page = pdf[0]
                try:
                    assert page.get_size() == (595, 842)
                    [image] = list(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]))
                    metadata = image.get_metadata()
                    assert (metadata.width, metadata.height) == (1653, 2339)
                    assert image.get_filters() == ["DCTDecode"]
                finally:
                    page.close()
        checked[f"{layout}up"] = len(volumes)
    return checked


def run_upload_smoke(api_url):
    """Reject malformed archives atomically, then import two distinct structured invoices."""
    base = api_url.rstrip("/")
    opener = _build_http_opener(base)

    def upload(name, payload):
        body, content_type = _encode_multipart_file("files", name, payload, "application/zip")
        status, _, reply = _http_request(
            opener, "POST", f"{base}/api/invoices/upload", body, {"Content-Type": content_type},
        )
        assert status == 200, status
        return json.loads(reply)[0]

    xml = synthetic_xml()
    bad = upload("invalid.zip", zip_payload([("invoice.xml", xml), ("../placeholder.txt", b"")]))
    assert bad["status"] == "error" and bad["id"] == 0
    other_number = "0" * 19 + "7"
    third_number = "0" * 19 + "8"
    data = zip_payload([
        ("primary.xml", xml),
        ("same.ofd", synthetic_ofd(xml)),
        ("other.ofd", synthetic_ofd(synthetic_xml(invoice_number=other_number, issue_date="A" * 60))),
        ("invalid-date.xml", synthetic_xml(invoice_number=third_number, issue_date="A" * 60)),
        ("notes.txt", b"ignore"),
    ])
    response = upload("synthetic.zip", data)
    assert response["status"] == "success", response
    ids = response["invoice_ids"]
    try:
        assert len(set(ids)) == 3
        for invoice_id, number in zip(ids, (SYNTH_INVOICE_NUMBER, other_number, third_number)):
            url = f"{base}/api/invoices/{invoice_id}"
            for _ in range(80):
                status, _, payload = _http_request(opener, "GET", url)
                assert status == 200
                detail = json.loads(payload)
                if detail["status"] not in IN_PROGRESS_STATUSES:
                    break
                time.sleep(0.25)
            assert detail["status"] not in IN_PROGRESS_STATUSES, detail
            assert detail["invoice_number"] == number, detail
            expected_date = EXPECTED_CORE_FIELDS["issue_date"] if number == SYNTH_INVOICE_NUMBER else None
            assert detail["issue_date"] == expected_date
            assert detail["ocr_result"]["issue_date"] == expected_date
            if expected_date is None:
                assert detail["status"] == "待审核"
            assert detail["seller_name"] == EXPECTED_CORE_FIELDS["seller_name"]
            assert float(detail["total_with_tax"]) == 1060
            status, headers, raw = _http_request(opener, "GET", f"{url}/file?inline=1")
            assert status == 200 and raw
            assert headers["content-disposition"].startswith("attachment;")
    finally:
        for invoice_id in ids:
            status, _, _ = _http_request(opener, "DELETE", f"{base}/api/invoices/{invoice_id}")
            assert status == 200, status
    return {"rejected_archives": 1, "stored_invoices": len(ids), "cleaned_up": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-root", type=Path, help="Keep synthetic inputs and outputs here (new directory)")
    parser.add_argument("--api-url", help="Also exercise ZIP / XML / OFD uploads against an isolated API")
    args = parser.parse_args()
    if args.out_root:
        args.out_root.mkdir(parents=True)
        checked = run_smoke(args.out_root)
    else:
        with TemporaryDirectory(prefix="invoice-cli-smoke-") as local:
            checked = run_smoke(Path(local))
    summary = {"status": "PASS", "invoices": 5, "files": 7, "volumes": checked}
    if args.api_url:
        summary["uploads"] = run_upload_smoke(args.api_url)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
