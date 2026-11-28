"""Compatibility tests verifying backend re-exports from invoice_core."""

import invoice_core
from app.services import invoice_service, ocr_service, prompts
from invoice_core import extract as core_extract
from invoice_core import prompts as core_prompts
from invoice_core import reconcile as core_reconcile


def test_ocr_service_reexports_field_extractor():
    assert ocr_service.FieldExtractor is core_extract.FieldExtractor
    assert ocr_service.get_field_extractor is core_extract.get_field_extractor
    assert ocr_service.get_field_extractor() is core_extract.get_field_extractor()


def test_invoice_service_reexports_reconcile_helpers():
    assert invoice_service.COMPARABLE_FIELDS is core_reconcile.COMPARABLE_FIELDS
    assert invoice_service.NUMERIC_FIELDS is core_reconcile.NUMERIC_FIELDS
    assert invoice_service._normalize_value is core_reconcile.normalize_value
    assert invoice_service._values_are_equal is core_reconcile.values_are_equal
    assert invoice_service._compare_and_resolve is core_reconcile.compare_and_resolve


def test_prompts_module_reexports_core_prompts():
    assert prompts.INVOICE_JSON_SCHEMA is core_prompts.INVOICE_JSON_SCHEMA
    assert prompts.REQUIRED_FIELDS is core_prompts.REQUIRED_FIELDS
    assert prompts.INVOICE_VISION_SYSTEM_PROMPT is core_prompts.INVOICE_VISION_SYSTEM_PROMPT
    assert prompts.INVOICE_VISION_PROMPT is core_prompts.INVOICE_VISION_PROMPT
    assert isinstance(invoice_core.__version__, str) and invoice_core.__version__
