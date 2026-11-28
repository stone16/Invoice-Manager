"""Check rule registry and unified execution entrypoint."""

from __future__ import annotations

from typing import Callable, Optional, Sequence

from invoice_core.checks.anomalies import (
    OFFICIAL_VERIFY_URL,
    check_consecutive,
    check_cross_year,
    check_over_limit,
    check_overdue,
    check_red_invoice,
    check_sum_mismatch,
)
from invoice_core.checks.buyer import check_buyer_mismatch, check_personal_buyer
from invoice_core.checks.completeness import check_missing_data
from invoice_core.checks.dedupe import (
    check_dup_file,
    check_dup_fuzzy,
    check_dup_number,
    check_dup_old,
)
from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger

CheckRule = Callable[[Sequence[InvoiceRecord], CheckContext, KnownLedger], list[CheckIssue]]

REGISTRY: list[CheckRule] = [
    check_dup_file,
    check_dup_number,
    check_dup_old,
    check_dup_fuzzy,
    check_red_invoice,
    check_buyer_mismatch,
    check_personal_buyer,
    check_cross_year,
    check_overdue,
    check_consecutive,
    check_sum_mismatch,
    check_over_limit,
    check_missing_data,
]


def run_checks(
    records: Sequence[InvoiceRecord],
    ctx: Optional[CheckContext] = None,
    known: Optional[KnownLedger] = None,
    *,
    rules: Optional[Sequence[CheckRule]] = None,
) -> list[CheckIssue]:
    """Execute all registered check rules against a batch of InvoiceRecord items."""
    effective_ctx = ctx if ctx is not None else CheckContext()
    effective_known = known if known is not None else KnownLedger()
    active_rules = rules if rules is not None else REGISTRY

    issues: list[CheckIssue] = []
    for rule in active_rules:
        issues.extend(rule(records, effective_ctx, effective_known))
    return issues


__all__ = [
    "CheckRule",
    "OFFICIAL_VERIFY_URL",
    "REGISTRY",
    "run_checks",
    "check_dup_file",
    "check_dup_number",
    "check_dup_old",
    "check_dup_fuzzy",
    "check_red_invoice",
    "check_buyer_mismatch",
    "check_personal_buyer",
    "check_cross_year",
    "check_overdue",
    "check_consecutive",
    "check_sum_mismatch",
    "check_over_limit",
    "check_missing_data",
]
