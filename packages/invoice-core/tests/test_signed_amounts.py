"""Signed invoice amounts must survive vision extraction and manual review routing."""

import json
import re

import pytest

from invoice_core.llm_json import parse_json_response
from invoice_core.prompts import INVOICE_JSON_SCHEMA
from invoice_core.reconcile import compare_and_resolve


@pytest.mark.parametrize("field", ["total_with_tax", "amount", "tax_amount"])
@pytest.mark.parametrize("raw, expected", [
    ("-106.00", "-106.00"),
    ("¥-1,060.00", "-1060.00"),
    ("-¥1,060.00", "-1060.00"),
    ("(106.00)", "-106.00"),
    ("（106.00）", "-106.00"),
    ("（￥1，060.00）", "-1060.00"),
    ("￥－106.00", "-106.00"),
    ("−106.00", "-106.00"),
    (-106, "-106"),
    ("106.00", "106.00"),
    ("¥1,060.00", "1060.00"),
    ("0.00", "0.00"),
])
def test_vision_amount_without_ocr(field, raw, expected):
    llm = parse_json_response(json.dumps({field: raw}))
    assert llm[field] == expected
    assert re.fullmatch(INVOICE_JSON_SCHEMA["properties"][field]["pattern"], expected)
    final, [diff] = compare_and_resolve({}, llm, has_llm=True)
    assert final[field] == diff["final_value"] == expected
    assert diff["source"] == "llm"
    assert diff["needs_review"] is expected.startswith("-")


@pytest.mark.parametrize("ocr, llm, expected, source, review", [
    ("-106.00", "-106", "-106.00", "matched", True),
    ("（106.00）", "-106", "-106.00", "matched", True),
    ("106.00", "-106", None, "conflict", True),
    ("-106.00", "106", None, "conflict", True),
    ("-106.00", None, "-106.00", "ocr", True),
    ("106.00", "106", "106.00", "matched", False),
    ("-0.00", "0", "-0.00", "matched", False),
])
def test_signed_reconciliation(ocr, llm, expected, source, review):
    final, [diff] = compare_and_resolve({"amount": ocr}, {"amount": llm}, has_llm=True)
    assert final["amount"] == diff["final_value"] == expected
    assert diff["source"] == source
    assert diff["needs_review"] is review


def test_ocr_only_negative_tax_requires_review_even_without_vision():
    final, [diff] = compare_and_resolve({"tax_amount": "-6.00", "amount": "100"}, {}, False)
    assert final["tax_amount"] == "-6.00"
    assert diff["field_name"] == "tax_amount"
    assert diff["needs_review"] is True


@pytest.mark.parametrize("raw", ["(106.00", "106.00)", "--106.00", "106-107", "-106.009"])
def test_malformed_amount_is_not_reduced_to_a_positive_substring(raw):
    assert parse_json_response(json.dumps({"amount": raw}))["amount"] is None
