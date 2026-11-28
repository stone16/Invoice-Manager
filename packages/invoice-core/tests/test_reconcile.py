"""Baseline snapshot tests for reconcile functions (recorded verbatim from c1ca829)."""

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

SYNTH_INV_NUM_1 = "0" * 16 + "0001"
SYNTH_INV_NUM_2 = "0" * 16 + "0002"


def test_constants_and_aliases():
    assert COMPARABLE_FIELDS == [
        "invoice_number",
        "issue_date",
        "buyer_name",
        "buyer_tax_id",
        "seller_name",
        "seller_tax_id",
        "item_name",
        "total_with_tax",
        "amount",
        "tax_amount",
        "tax_rate",
    ]
    assert NUMERIC_FIELDS == ["total_with_tax", "amount", "tax_amount"]
    assert _normalize_value is normalize_value
    assert _values_are_equal is values_are_equal
    assert _compare_and_resolve is compare_and_resolve


def test_normalize_value_snapshot():
    assert normalize_value(None) is None
    assert normalize_value("") is None
    assert normalize_value("   ") is None
    assert normalize_value("  abc  ") == "abc"
    assert normalize_value(123) == "123"
    assert normalize_value(12.5) == "12.5"


def test_values_are_equal_snapshot():
    assert values_are_equal("buyer_name", None, None) is True
    assert values_are_equal("buyer_name", "A", None) is False
    assert values_are_equal("buyer_name", "示例公司", "示例公司") is True
    assert values_are_equal("buyer_name", "甲公司", "乙公司") is False
    assert values_are_equal("total_with_tax", "330.00", "330") is True
    assert values_are_equal("amount", "¥1,234.50", "1234.5") is True
    assert values_are_equal("tax_amount", "￥0.00", "0") is True
    assert values_are_equal("total_with_tax", "100.00", "100.01") is False
    assert values_are_equal("amount", "N/A", "N/A") is True
    assert values_are_equal("amount", "N/A", "NONE") is False
    assert values_are_equal("invoice_number", "00123", "123") is False


def test_compare_and_resolve_no_llm_snapshot():
    final_fields, diffs = compare_and_resolve(
        {"invoice_number": SYNTH_INV_NUM_1, "total_with_tax": "100.00", "buyer_name": "甲公司"},
        {"invoice_number": SYNTH_INV_NUM_2, "total_with_tax": "999.00"},
        has_llm=False,
    )
    assert final_fields == {
        "invoice_number": SYNTH_INV_NUM_1,
        "issue_date": None,
        "buyer_name": "甲公司",
        "buyer_tax_id": None,
        "seller_name": None,
        "seller_tax_id": None,
        "item_name": None,
        "total_with_tax": "100.00",
        "amount": None,
        "tax_amount": None,
        "tax_rate": None,
    }
    assert diffs == []


def test_compare_and_resolve_with_llm_mixed_snapshot():
    final_fields, diffs = compare_and_resolve(
        {
            "invoice_number": SYNTH_INV_NUM_1,
            "issue_date": "2025-11-05",
            "buyer_name": "示例买方公司",
            "buyer_tax_id": None,
            "seller_name": "示例卖方公司",
            "seller_tax_id": "TESTSELLER00000001",
            "item_name": "OCR项目",
            "total_with_tax": "¥1,060.00",
            "amount": "1000.00",
            "tax_amount": "60.00",
            "tax_rate": "6%",
        },
        {
            "invoice_number": SYNTH_INV_NUM_1,
            "issue_date": "2025-11-06",
            "buyer_name": "示例买方公司",
            "buyer_tax_id": "TESTBUYER000000001",
            "seller_name": None,
            "seller_tax_id": "TESTSELLER00000001",
            "item_name": "LLM项目",
            "total_with_tax": "1060",
            "amount": "1000.0",
            "tax_amount": "60",
            "tax_rate": None,
        },
        has_llm=True,
    )

    assert final_fields == {
        "invoice_number": SYNTH_INV_NUM_1,
        "issue_date": None,
        "buyer_name": "示例买方公司",
        "buyer_tax_id": "TESTBUYER000000001",
        "seller_name": "示例卖方公司",
        "seller_tax_id": "TESTSELLER00000001",
        "item_name": None,
        "total_with_tax": "¥1,060.00",
        "amount": "1000.00",
        "tax_amount": "60.00",
        "tax_rate": "6%",
    }
    assert diffs == [
        {
            "field_name": "invoice_number",
            "ocr_value": SYNTH_INV_NUM_1,
            "llm_value": SYNTH_INV_NUM_1,
            "final_value": SYNTH_INV_NUM_1,
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "issue_date",
            "ocr_value": "2025-11-05",
            "llm_value": "2025-11-06",
            "final_value": None,
            "source": "conflict",
            "needs_review": True,
        },
        {
            "field_name": "buyer_name",
            "ocr_value": "示例买方公司",
            "llm_value": "示例买方公司",
            "final_value": "示例买方公司",
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "buyer_tax_id",
            "ocr_value": None,
            "llm_value": "TESTBUYER000000001",
            "final_value": "TESTBUYER000000001",
            "source": "llm",
            "needs_review": False,
        },
        {
            "field_name": "seller_name",
            "ocr_value": "示例卖方公司",
            "llm_value": None,
            "final_value": "示例卖方公司",
            "source": "ocr",
            "needs_review": False,
        },
        {
            "field_name": "seller_tax_id",
            "ocr_value": "TESTSELLER00000001",
            "llm_value": "TESTSELLER00000001",
            "final_value": "TESTSELLER00000001",
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "item_name",
            "ocr_value": "OCR项目",
            "llm_value": "LLM项目",
            "final_value": None,
            "source": "conflict",
            "needs_review": True,
        },
        {
            "field_name": "total_with_tax",
            "ocr_value": "¥1,060.00",
            "llm_value": "1060",
            "final_value": "¥1,060.00",
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "amount",
            "ocr_value": "1000.00",
            "llm_value": "1000.0",
            "final_value": "1000.00",
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "tax_amount",
            "ocr_value": "60.00",
            "llm_value": "60",
            "final_value": "60.00",
            "source": "matched",
            "needs_review": False,
        },
        {
            "field_name": "tax_rate",
            "ocr_value": "6%",
            "llm_value": None,
            "final_value": "6%",
            "source": "ocr",
            "needs_review": False,
        },
    ]
