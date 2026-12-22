"""JSON parsing and field normalization for LLM invoice responses."""

import json
import logging
import re
from typing import Any, Dict, Optional

from invoice_core.prompts import REQUIRED_FIELDS

logger = logging.getLogger(__name__)


def normalize_field_value(field_name: str, value: Any) -> Optional[str]:
    """Normalize and validate a single field value."""
    if value is None:
        return None

    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None

    cleaned = value.strip()
    if not cleaned:
        return None

    if field_name in ['total_with_tax', 'amount', 'tax_amount']:
        cleaned = re.sub(r'[¥￥$€,，\s]', '', cleaned)
        cleaned = cleaned.translate(str.maketrans("－−（）", "--()")).removesuffix("元")
        if cleaned.startswith("(") and cleaned.endswith(")"):
            cleaned = "-" + cleaned[1:-1]
        match = re.fullmatch(r'[+-]?\d+(?:\.\d{1,2})?', cleaned)
        return cleaned.lstrip("+") if match else None

    if field_name == 'issue_date':
        match = re.search(r'(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})', cleaned)
        if match:
            year, month, day = match.groups()
            return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', cleaned):
            return cleaned
        return None

    if field_name == 'invoice_number':
        cleaned = re.sub(r'[\s-]+', '', cleaned)
        return cleaned if re.fullmatch(r'\d{8,20}', cleaned) else None

    if field_name == 'invoice_code':
        cleaned = re.sub(r'[\s-]+', '', cleaned)
        return cleaned if re.fullmatch(r'\d{10,12}', cleaned) else None

    if field_name in ['buyer_tax_id', 'seller_tax_id']:
        cleaned = re.sub(r'\s+', '', cleaned.upper())
        return cleaned if re.fullmatch(r'[A-Z0-9]{15,20}', cleaned) else None

    if field_name == 'tax_rate':
        if cleaned == '免税':
            return cleaned
        return cleaned if re.fullmatch(r'\d+%', cleaned) else None

    return cleaned


def parse_json_response(content: str, provider_name: str = "llm") -> Dict[str, Any]:
    """Parse JSON from LLM response by verifying a JSON object, ignoring unknown keys, and normalizing expected fields.

    Args:
        content: Raw response content from LLM
        provider_name: Name of the provider for logging

    Returns:
        Normalized dictionary of expected invoice fields
    """
    # Try to extract JSON from response
    if content.startswith("```"):
        # Remove markdown code blocks
        content = content.split("```")[1]
        if content.startswith("json"):
            content = content[4:]
        content = content.strip()

    raw_fields = json.loads(content)
    if not isinstance(raw_fields, dict):
        raise json.JSONDecodeError("LLM response is not a JSON object", content, 0)

    fields: Dict[str, Optional[str]] = {}
    for field in REQUIRED_FIELDS:
        fields[field] = normalize_field_value(field, raw_fields.get(field))

    logger.info(f"LLM ({provider_name}) extracted fields: {list(fields.keys())}")
    return fields


# Compatibility aliases matching original backend method/helper names
_normalize_field_value = normalize_field_value
_parse_json_response = parse_json_response
