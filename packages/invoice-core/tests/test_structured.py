from io import BytesIO
import stat
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from invoice_core.parsers.structured import Budget, InvalidInput, iter_invoices

XML = b"""<EInvoice><Header><EIid>""" + b"0" * 19 + b"""1</EIid></Header>
<EInvoiceData><BasicInformation><IssueTime>2026-01-02T12:30:00</IssueTime></BasicInformation>
<SellerInformation><SellerName>Synthetic seller</SellerName><SellerId>FAKE-ID</SellerId></SellerInformation>
<InvoiceSummary><TotalAmWithoutTax>-17.50</TotalAmWithoutTax><TotalTaxAm>-0.50</TotalTaxAm>
<TotalTax-includedAmount>-18.00</TotalTax-includedAmount></InvoiceSummary></EInvoiceData></EInvoice>"""


def archive(entries):
    output = BytesIO()
    with ZipFile(output, "w") as zipped:
        for name, data in entries:
            zipped.writestr(name, data)
    return output.getvalue()


def ofd(xml=XML):
    return archive([
        ("OFD.xml", b'<ofd:OFD xmlns:ofd="urn:ofd"><ofd:DocBody><ofd:DocRoot>Doc/Document.xml</ofd:DocRoot></ofd:DocBody></ofd:OFD>'),
        ("Doc/Document.xml", b"<Document><Attachments>Files.xml</Attachments></Document>"),
        ("Doc/Files.xml", b"<Attachments><Attachment><FileLoc>invoice.xml</FileLoc></Attachment></Attachments>"),
        ("Doc/invoice.xml", xml),
    ])


def test_xml_and_nested_ofd_share_budget():
    data = archive([("invoice.ofd", ofd()), ("notes.txt", b"skip")])
    [item] = list(iter_invoices("batch.zip", data, Budget(max_depth=2, max_files=7)))
    assert item.fields["seller_name"] == "Synthetic seller"
    assert item.fields["issue_date"] == "2026-01-02"
    assert item.fields["total_with_tax"] == "-18.00"
    for budget in (Budget(max_depth=1), Budget(max_files=6), Budget(max_bytes=len(data))):
        with pytest.raises(InvalidInput):
            list(iter_invoices("batch.zip", data, budget))


@pytest.mark.parametrize("name", ["../skip.txt", "/skip.txt", "C:skip.txt", "a\\b.txt", "a//b.txt", "AUX.txt"])
def test_dangerous_entries_reject_whole_archive(name):
    with pytest.raises(InvalidInput):
        list(iter_invoices("batch.zip", archive([("invoice.xml", XML), (name, b"x")]), Budget()))


@pytest.mark.parametrize("data", [
    b'<!DOCTYPE EInvoice SYSTEM "file:///placeholder"><EInvoice/>',
    '<?xml version="1.0"?><!DOCTYPE EInvoice [<!ENTITY placeholder "placeholder">]><EInvoice>&placeholder;</EInvoice>'.encode("utf-16"),
])
def test_reject_xml_declarations_in_direct_and_ofd_inputs(data):
    for name, payload in (("test.xml", data), ("test.ofd", ofd(data))):
        with pytest.raises(InvalidInput):
            list(iter_invoices(name, payload, Budget()))


def test_filter_unrelated_xml_and_reject_ambiguous_zip_members():
    assert list(iter_invoices("notes.xml", b"<Notes/>", Budget())) == []
    for entries in [
        [("Invoice.xml", XML), ("invoice.xml", XML)],
        [("Folder", b"a"), ("folder/entry.txt", b"b")],
        [("Folder/a.txt", b"a"), ("folder/b.txt", b"b")],
    ]:
        with pytest.raises(InvalidInput):
            list(iter_invoices("batch.zip", archive(entries), Budget()))


def test_deny_archive_links_and_count_expansion_of_filtered_files():
    link = ZipInfo("placeholder.txt")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(InvalidInput, match="Unsafe archive entry"):
        list(iter_invoices("batch.zip", archive([(link, b"placeholder")]), Budget()))

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as zipped:
        zipped.writestr("irrelevant.txt", b"z" * 4096)
    data = output.getvalue()
    assert len(data) < 500
    assert list(iter_invoices("batch.zip", data, Budget(max_bytes=5000))) == []
    with pytest.raises(InvalidInput, match="Input limit"):
        list(iter_invoices("batch.zip", data, Budget(max_bytes=1000)))


def test_ofd_uses_referenced_custom_tag_data_and_ignores_unreferenced_xml():
    payload = archive([
        ("OFD.xml", b"<OFD><DocBody><DocRoot>/Doc/Document.xml</DocRoot></DocBody></OFD>"),
        ("Doc/Document.xml", b"<Document><CustomTags>Tags/List.xml</CustomTags></Document>"),
        ("Doc/Tags/List.xml", b"<CustomTags><CustomTag><FileLoc>Data.xml</FileLoc></CustomTag></CustomTags>"),
        ("Doc/Tags/Data.xml", XML),
        ("Doc/decoy.xml", XML.replace(b"Synthetic seller", b"Unreferenced placeholder")),
    ])
    [invoice] = list(iter_invoices("invoice.ofd", payload, Budget()))
    assert invoice.fields["seller_name"] == "Synthetic seller"


@pytest.mark.parametrize("issue_date", [b"A" * 60, b"2026-02-30", b"2026-01-02Tinvalid"])
def test_invalid_dates_are_missing_in_xml_and_ofd(issue_date):
    xml = XML.replace(b"2026-01-02T12:30:00", issue_date)
    for name, data in [("invoice.xml", xml), ("invoice.ofd", ofd(xml))]:
        [invoice] = list(iter_invoices(name, data, Budget()))
        assert "issue_date" not in invoice.fields
        assert invoice.fields["total_with_tax"] == "-18.00"


def test_basic_information_totals_and_valid_timezone():
    before, rest = XML.split(b"<InvoiceSummary>")
    totals, after = rest.split(b"</InvoiceSummary>")
    xml = before.replace(b"</BasicInformation>", totals + b"</BasicInformation>") + after
    xml = xml.replace(b"2026-01-02T12:30:00", b"2026-01-02T12:30:00Z")
    [invoice] = list(iter_invoices("invoice.xml", xml, Budget()))
    assert invoice.fields["issue_date"] == "2026-01-02"
    assert {key: invoice.fields[key] for key in ("amount", "tax_amount", "total_with_tax")} == {
        "amount": "-17.50", "tax_amount": "-0.50", "total_with_tax": "-18.00",
    }


def test_finder_metadata_is_ignored_but_still_validated_and_charged():
    entries = [("invoice.xml", XML), (".DS_Store", b"meta"), ("__MACOSX/._invoice.xml", b"meta")]
    [invoice] = list(iter_invoices("batch.zip", archive(entries), Budget(max_files=4)))
    assert invoice.name == "invoice.xml"
    with pytest.raises(InvalidInput, match="Input limit"):
        list(iter_invoices("batch.zip", archive(entries), Budget(max_files=3)))
    with pytest.raises(InvalidInput, match="Unsafe archive path"):
        list(iter_invoices("batch.zip", archive(entries + [("__MACOSX/../._x", b"x")]), Budget()))


def test_ofd_reference_budget_still_charges_repeated_paths():
    payload = archive([
        ("OFD.xml", b"<OFD><DocBody>" + b"<DocRoot>Document.xml</DocRoot>" * 4 + b"</DocBody></OFD>"),
        ("Document.xml", b"<Document><Attachments>Files.xml</Attachments></Document>"),
        ("Files.xml", b"<Attachments><Attachment><FileLoc>data.xml</FileLoc></Attachment></Attachments>"),
        ("data.xml", XML),
    ])
    with pytest.raises(InvalidInput, match="OFD reference limit"):
        list(iter_invoices("invoice.ofd", payload, Budget(max_files=5)))
    [invoice] = list(iter_invoices("invoice.ofd", payload, Budget(max_files=6)))
    assert invoice.fields["seller_name"] == "Synthetic seller"


def test_ofd_deduplicates_normalized_document_and_index_visits():
    payload = archive([
        ("OFD.xml", b"<OFD><DocBody><DocRoot>First.xml</DocRoot><DocRoot>/FIRST.xml</DocRoot>"
                    b"<DocRoot>Second.xml</DocRoot></DocBody></OFD>"),
        ("First.xml", b"<Document><Attachments>Shared.xml</Attachments><CustomTags>/SHARED.xml</CustomTags></Document>"),
        ("Second.xml", b"<Document><Attachments>/Shared.xml</Attachments><CustomTags>InvoiceTags.xml</CustomTags></Document>"),
        ("Shared.xml", b"<Attachments><Attachment><FileLoc>unrelated.xml</FileLoc></Attachment></Attachments>"),
        ("InvoiceTags.xml", b"<CustomTags><CustomTag><FileLoc>data.xml</FileLoc></CustomTag></CustomTags>"),
        ("data.xml", XML),
    ])
    [invoice] = list(iter_invoices("invoice.ofd", payload, Budget(max_files=9)))
    assert invoice.fields["seller_name"] == "Synthetic seller"


def test_fractional_issue_date_matches_supported_python_versions():
    xml = XML.replace(b"2026-01-02T12:30:00", b"2026-01-02T12:30:00.1Z")
    [invoice] = list(iter_invoices("invoice.xml", xml, Budget()))
    assert invoice.fields["issue_date"] == "2026-01-02"


def test_ofd_relative_reference_uses_validated_archive_spelling():
    folder = "İ" * 86
    payload = archive([
        ("OFD.xml", f"<OFD><DocBody><DocRoot>{folder}/Doc.xml</DocRoot></DocBody></OFD>".encode()),
        (f"{folder}/Doc.xml", b"<Document><Attachments>Files.xml</Attachments></Document>"),
        (f"{folder}/Files.xml", b"<Attachments><Attachment><FileLoc>data.xml</FileLoc></Attachment></Attachments>"),
        (f"{folder}/data.xml", XML),
    ])
    [invoice] = list(iter_invoices("invoice.ofd", payload, Budget()))
    assert invoice.fields["seller_name"] == "Synthetic seller"


def test_dot_only_extension_is_supported_for_direct_inputs():
    [invoice] = list(iter_invoices(".XML", XML, Budget()))
    assert invoice.format == "xml"
    with pytest.raises(InvalidInput, match="Unsafe archive path"):
        list(iter_invoices("batch.zip", archive([(".XML", XML)]), Budget()))
