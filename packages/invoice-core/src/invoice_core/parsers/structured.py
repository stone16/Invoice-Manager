"""Bounded structured invoice ingestion for local batches and uploads."""

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import PurePosixPath
import re
import stat
import unicodedata
import zlib
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from invoice_core.extract import get_field_extractor
from invoice_core.parsers.pdf_text import extract_pdf_text_layer

INVOICE_FORMATS = frozenset({"pdf", "xml", "ofd"})
STRUCTURED_FORMATS = frozenset({"xml", "ofd"})
MAX_FILE_BYTES = 10 * 1024 * 1024
_RESERVED = re.compile(r"(?i)^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\.|$)")


def filename_extension(name: str) -> str:
    _, separator, extension = PurePosixPath(name).name.rpartition(".")
    return extension.lower() if separator else ""


class InvalidInput(ValueError):
    """An input violated the format or resource constraints."""


@dataclass
class Budget:
    max_files: int = 500
    max_bytes: int = 500 * 1024 * 1024
    max_depth: int = 3
    max_file_bytes: int = MAX_FILE_BYTES
    files: int = 0
    size: int = 0

    def charge(self, size):
        self.files += 1
        self.size += size
        if self.files > self.max_files or self.size > self.max_bytes or size > self.max_file_bytes:
            raise InvalidInput("Input limit exceeded")


@dataclass
class Source:
    name: str
    format: str
    data: bytes
    fields: dict
    text: str = ""
    member_path: tuple[str, ...] = ()


def _finder_metadata(parts):
    return parts[-1] == ".DS_Store" or (parts[0] == "__MACOSX" and parts[-1].startswith("._"))


def _member_path(name):
    parts = name.split("/")
    if len(name) > 1024 or len(parts) > 32 or any(
        not part or part in {".", ".."} or part != part.rstrip(" .") or part.startswith(" ")
        or (part.startswith(".") and not (index == len(parts) - 1 and _finder_metadata(parts)))
        or len(part.encode("utf-8")) > 255
        or any(ord(c) < 32 or ord(c) == 127 or c in '\\:*?"<>|' for c in part)
        or _RESERVED.match(part)
        for index, part in enumerate(parts)
    ):
        raise InvalidInput("Unsafe archive path")
    return "/".join(unicodedata.normalize("NFC", part).casefold() for part in parts)


def _members(data, budget, depth):
    if depth > budget.max_depth:
        raise InvalidInput("Archive nesting limit exceeded")
    paths = {}
    spellings = {}
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            # Validate the whole directory before returning any members.
            for entry in entries:
                name = entry.orig_filename
                if not name:
                    raise InvalidInput("Empty archive path")
                directory = entry.is_dir()
                key = _member_path(name[:-1] if directory else name)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    name != entry.filename or key in paths or entry.flag_bits & 0x41
                    or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                    or mode not in {0, stat.S_IFDIR if directory else stat.S_IFREG}
                    or (entry.external_attr & 0x10 and not directory)
                    or (directory and entry.file_size)
                ):
                    raise InvalidInput("Unsafe archive entry")
                paths[key] = directory
                raw_parts = name.rstrip("/").split("/")
                key_parts = key.split("/")
                for end in range(1, len(raw_parts) + 1):
                    prefix = "/".join(key_parts[:end])
                    spelling = "/".join(raw_parts[:end])
                    if spellings.setdefault(prefix, spelling) != spelling:
                        raise InvalidInput("Ambiguous archive path spelling")
                budget.charge(entry.file_size)
            for key in paths:
                if any(paths.get(str(parent)) is False for parent in PurePosixPath(key).parents):
                    raise InvalidInput("Conflicting archive entries")
            for entry in entries:
                if not entry.is_dir():
                    with archive.open(entry) as member:
                        payload = member.read(entry.file_size + 1)
                    if len(payload) != entry.file_size:
                        raise InvalidInput("Invalid archive member size")
                    if not _finder_metadata(entry.filename.split("/")):
                        yield entry.filename, payload
    except (BadZipFile, RuntimeError, OSError, EOFError, UnicodeError, zlib.error) as exc:
        raise InvalidInput("Invalid archive") from exc


def _xml(data):
    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    depth = 0
    nodes = 0

    def start(tag, attrs):
        nonlocal depth, nodes
        depth += 1
        nodes += 1
        if depth > 64 or nodes > 100_000:
            raise InvalidInput("XML complexity limit exceeded")
        builder.start(tag.rsplit("}", 1)[-1], {})

    def end(tag):
        nonlocal depth
        depth -= 1
        builder.end(tag.rsplit("}", 1)[-1])

    def reject(*args):
        raise InvalidInput("XML declarations and external entities are prohibited")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.StartDoctypeDeclHandler = reject
    parser.ExternalEntityRefHandler = reject
    try:
        parser.Parse(data, True)
        return builder.close()
    except (expat.ExpatError, ValueError, LookupError) as exc:
        raise InvalidInput("Invalid XML") from exc


_XML_FIELDS = {
    "invoice_number": (".//Header/EIid", ".//InvoiceNumber", ".//InvoiceNo"),
    "invoice_code": (".//InvoiceCode",),
    "invoice_type": (".//EInvoiceType/LabelName", ".//InvoiceType"),
    "issue_date": (".//IssueTime", ".//InvoiceDate", ".//IssueDate"),
    "buyer_name": (".//BuyerInformation/BuyerName", ".//BuyerName"),
    "buyer_tax_id": (".//BuyerInformation/BuyerId", ".//BuyerIdNum", ".//BuyerTaxId"),
    "seller_name": (".//SellerInformation/SellerName", ".//SellerName"),
    "seller_tax_id": (".//SellerInformation/SellerId", ".//SellerIdNum", ".//SellerTaxId"),
    "item_name": (".//ItemInformation/ItemName", ".//ItemName"),
    "amount": (".//InvoiceSummary/TotalAmWithoutTax", ".//BasicInformation/TotalAmWithoutTax", ".//TotalAmountWithoutTax", ".//AmountWithoutTax"),
    "tax_amount": (".//InvoiceSummary/TotalTaxAm", ".//BasicInformation/TotalTaxAm", ".//TotalTaxAmount", ".//TaxAmount"),
    "total_with_tax": (".//InvoiceSummary/TotalTax-includedAmount", ".//BasicInformation/TotalTax-includedAmount", ".//TotalWithTax"),
    "tax_rate": (".//TaxRate",),
}


def _invoice_fields(root):
    if root.tag.lower() != "einvoice":
        return {}
    fields = {}
    for field, paths in _XML_FIELDS.items():
        for path in paths:
            value = (root.findtext(path) or "").strip()
            limit = 20 if field == "tax_rate" else 50 if field.endswith(("_id", "_number", "_code")) else 255
            if field in {"amount", "tax_amount", "total_with_tax"} and not re.fullmatch(
                r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,2})?", value,
            ):
                continue
            if field == "issue_date":
                if len(value) > 50 or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ].+)?", value):
                    continue
                try:
                    timestamp = value[:-1] + "+00:00" if value.endswith("Z") else value
                    timestamp = re.sub(
                        r"([T ][0-9]{2}:[0-9]{2}:[0-9]{2})[.,]([0-9]+)",
                        lambda match: match[1] + "." + match[2][:6].ljust(6, "0"),
                        timestamp,
                    )
                    value = datetime.fromisoformat(timestamp).date().isoformat()
                except ValueError:
                    continue
            if value and len(value) <= limit:
                fields[field] = value
                break
    return fields


def _ofd_fields(data, budget, depth):
    documents = {}
    invoice_data = {}
    for name, payload in _members(data, budget, depth):
        suffix = PurePosixPath(name).suffix.lower()
        if suffix in {".zip", ".ofd"}:
            raise InvalidInput("Unexpected archive inside OFD")
        if suffix != ".xml":
            continue
        key = _member_path(name)
        root = _xml(payload)
        if root.tag.lower() == "einvoice":
            invoice_data[key] = _invoice_fields(root)
            continue
        if root.tag == "OFD":
            refs = root.findall("./DocBody/DocRoot")
        elif root.tag == "Document":
            refs = root.findall("./Attachments") + root.findall("./CustomTags")
        elif root.tag in {"Attachments", "CustomTags"}:
            refs = root.findall(".//FileLoc")
        else:
            continue
        locations = [(ref.text or "").strip() for ref in refs]
        if len(locations) > budget.max_files or any(len(loc) > 1024 for loc in locations):
            raise InvalidInput("OFD reference limit exceeded")
        documents[key] = name, root.tag, locations

    # Charge each path validation, including aliases, before skipping repeated visits.
    remaining_references = budget.max_files

    def resolve(base, location):
        nonlocal remaining_references
        remaining_references -= 1
        if remaining_references < 0:
            raise InvalidInput("OFD reference limit exceeded")
        if not location:
            raise InvalidInput("Empty OFD reference")
        if location.startswith("/"):
            return _member_path(location[1:])
        # Validate the reference before pathlib drops any repeated separators.
        _member_path(location)
        return _member_path(str(PurePosixPath(base).parent / location))

    manifest_name, manifest_type, references = documents.get("ofd.xml", ("", None, []))
    if manifest_type != "OFD" or not references:
        raise InvalidInput("Missing OFD manifest or document reference")

    candidates = {}
    visited_documents = set()
    visited_indexes = set()
    for ref in references:
        key = resolve(manifest_name, ref)
        if key in visited_documents:
            continue
        visited_documents.add(key)
        document_name, kind, indexes = documents.get(key, ("", None, []))
        if kind != "Document":
            raise InvalidInput("Missing OFD document")
        for index in indexes:
            index_key = resolve(document_name, index)
            if index_key in visited_indexes:
                continue
            visited_indexes.add(index_key)
            index_name, kind, locations = documents.get(index_key, ("", None, []))
            if kind not in {"Attachments", "CustomTags"}:
                raise InvalidInput("Missing OFD metadata index")
            for location in locations:
                member_key = resolve(index_name, location)
                if invoice_data.get(member_key):
                    candidates[member_key] = invoice_data[member_key]
    if len(candidates) > 1:
        raise InvalidInput("Ambiguous OFD invoice data")
    return next(iter(candidates.values()), {})


def parse_pdf(data):
    text, useful = extract_pdf_text_layer(data)
    return (get_field_extractor().extract_fields(text) if useful else {}), text


def _invoices(name, data, budget, formats, depth, path, extract_pdf):
    fmt = filename_extension(name)
    if fmt == "zip":
        for member, payload in _members(data, budget, depth + 1):
            yield from _invoices(
                member, payload, budget, formats, depth + 1, path + (_member_path(member),), extract_pdf,
            )
    elif fmt in formats:
        text = ""
        if fmt == "xml":
            root = _xml(data)
            if root.tag.lower() != "einvoice":
                return
            fields = _invoice_fields(root)
        elif fmt == "ofd":
            fields = _ofd_fields(data, budget, depth + 1)
        elif fmt == "pdf" and extract_pdf:
            fields, text = parse_pdf(data)
        else:
            fields = {}
        yield Source(PurePosixPath(name).name, fmt, data, fields, text, path)


def iter_invoices(name, data, budget, formats=INVOICE_FORMATS, *, extract_pdf=True):
    """Yield invoice files without extracting any archive paths to disk."""
    budget.charge(len(data))
    yield from _invoices(name, data, budget, formats, depth=0, path=(), extract_pdf=extract_pdf)


def digital_number(fields):
    """Return a canonical digital invoice identity, if present."""
    number = str(fields.get("invoice_number") or "").strip()
    return number if re.fullmatch(r"[0-9]{20}", number) else None
