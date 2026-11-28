"""Pure-Python core package for invoice parsing, field extraction, and reconciliation."""

from invoice_core.checks import REGISTRY, run_checks
from invoice_core.export import (
    CorruptSourceFileError,
    MergeSource,
    amount_to_chinese_upper,
    build_reimbursement_excel,
    infer_category,
    merge_sources_to_pdf,
)
from invoice_core.extract import FieldExtractor, get_field_extractor
from invoice_core.llm_json import (
    _normalize_field_value,
    _parse_json_response,
    normalize_field_value,
    parse_json_response,
)
from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger
from invoice_core.parsers.pdf_text import extract_pdf_text_layer, render_pdf_pages
from invoice_core.parsers.vision import (
    VisionAPIError,
    build_vision_messages,
    build_vision_payload,
    parse_invoice_with_vision,
)
from invoice_core.prompts import (
    INVOICE_JSON_SCHEMA,
    INVOICE_VISION_PROMPT,
    INVOICE_VISION_SYSTEM_PROMPT,
    REQUIRED_FIELDS,
)
from invoice_core.reconcile import (
    COMPARABLE_FIELDS,
    NUMERIC_FIELDS,
    _compare_and_resolve,
    _normalize_value,
    _values_are_equal,
    compare_and_resolve,
    normalize_value,
    values_are_equal,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "FieldExtractor",
    "get_field_extractor",
    "COMPARABLE_FIELDS",
    "NUMERIC_FIELDS",
    "compare_and_resolve",
    "normalize_value",
    "values_are_equal",
    "_compare_and_resolve",
    "_normalize_value",
    "_values_are_equal",
    "normalize_field_value",
    "parse_json_response",
    "_normalize_field_value",
    "_parse_json_response",
    "INVOICE_JSON_SCHEMA",
    "REQUIRED_FIELDS",
    "INVOICE_VISION_SYSTEM_PROMPT",
    "INVOICE_VISION_PROMPT",
    "extract_pdf_text_layer",
    "render_pdf_pages",
    "VisionAPIError",
    "build_vision_messages",
    "build_vision_payload",
    "parse_invoice_with_vision",
    "InvoiceRecord",
    "CheckIssue",
    "CheckContext",
    "KnownLedger",
    "REGISTRY",
    "run_checks",
    "amount_to_chinese_upper",
    "infer_category",
    "build_reimbursement_excel",
    "CorruptSourceFileError",
    "MergeSource",
    "merge_sources_to_pdf",
]
