"""Baseline snapshot tests for llm_json parsing and normalization (recorded from c1ca829)."""

import json

import pytest

from invoice_core.llm_json import (
    _normalize_field_value,
    _parse_json_response,
    normalize_field_value,
    parse_json_response,
)

SYNTH_INV_NUM_1 = "0" * 16 + "0001"

VALID_PAYLOAD = {
    "invoice_number": f" {SYNTH_INV_NUM_1} ",
    "invoice_code": "1234-5678-9012",
    "issue_date": "2025年11月5日",
    "buyer_name": " 示例买方科技有限公司 ",
    "buyer_tax_id": " testbuyer000000001 ",
    "seller_name": "示例卖方服务有限公司",
    "seller_tax_id": "TESTSELLER00000001",
    "item_name": "*技术服务*咨询费",
    "total_with_tax": "¥8,600.00",
    "amount": 8600,
    "tax_amount": 0.0,
    "tax_rate": "免税",
    "extra_ignored": "should-be-dropped",
}

EXPECTED_VALID = {
    "invoice_number": SYNTH_INV_NUM_1,
    "invoice_code": "123456789012",
    "issue_date": "2025-11-05",
    "buyer_name": "示例买方科技有限公司",
    "buyer_tax_id": "TESTBUYER000000001",
    "seller_name": "示例卖方服务有限公司",
    "seller_tax_id": "TESTSELLER00000001",
    "item_name": "*技术服务*咨询费",
    "total_with_tax": "8600.00",
    "amount": "8600",
    "tax_amount": "0.0",
    "tax_rate": "免税",
}


def test_aliases():
    assert _normalize_field_value is normalize_field_value
    assert _parse_json_response is parse_json_response


def test_parse_bare_and_fenced_json_snapshot():
    raw_json = json.dumps(VALID_PAYLOAD, ensure_ascii=False)
    assert parse_json_response(raw_json, "test") == EXPECTED_VALID
    assert parse_json_response(f"```json\n{raw_json}\n```", "test") == EXPECTED_VALID
    assert parse_json_response(f"```\n{raw_json}\n```", "test") == EXPECTED_VALID


def test_parse_invalid_fields_normalized_to_none_snapshot():
    content = json.dumps(
        {
            "invoice_number": "ABC",
            "invoice_code": "123",
            "issue_date": "2025/1/9",
            "buyer_name": "",
            "buyer_tax_id": "123",
            "seller_name": None,
            "seller_tax_id": "SHORT",
            "item_name": ["not-a-str"],
            "total_with_tax": "not-a-number",
            "amount": "  ",
            "tax_amount": None,
            "tax_rate": "6 %",
        }
    )
    assert parse_json_response(content, "test") == {
        "invoice_number": None,
        "invoice_code": None,
        "issue_date": "2025-01-09",
        "buyer_name": None,
        "buyer_tax_id": None,
        "seller_name": None,
        "seller_tax_id": None,
        "item_name": None,
        "total_with_tax": None,
        "amount": None,
        "tax_amount": None,
        "tax_rate": None,
    }


@pytest.mark.parametrize(
    "raw",
    [
        f"Here is the JSON:\n{json.dumps(VALID_PAYLOAD, ensure_ascii=False)}\nThanks!",
        "[1, 2, 3]",
        "{bad json",
    ],
)
def test_parse_non_json_object_raises_json_decode_error(raw: str):
    """Preserves c1ca829 behavior: surrounding text, non-dict JSON, and malformed JSON raise JSONDecodeError."""
    with pytest.raises(json.JSONDecodeError):
        parse_json_response(raw, "test")
