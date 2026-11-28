"""Anomaly detection rules: RED_INVOICE, CROSS_YEAR, OVERDUE, CONSECUTIVE, SUM_MISMATCH, OVER_LIMIT."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Sequence

from invoice_core.checks.dedupe import build_seller_key_map
from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger

OFFICIAL_VERIFY_URL = "https://inv-veri.chinatax.gov.cn"
_RED_KEYWORDS = ("红字", "冲红", "作废", "销项负数")
_DIGITS_ONLY_RE = re.compile(r"^\d{6,}$")


def _norm_str(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", value).strip()


def check_red_invoice(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn on negative amounts or red-ink/cancelled invoice keywords."""
    del ctx, known
    issues: list[CheckIssue] = []

    for rec in records:
        negative_fields: list[str] = []
        if rec.total_with_tax is not None and rec.total_with_tax < Decimal("0"):
            negative_fields.append(f"价税合计={rec.total_with_tax}")
        if rec.amount is not None and rec.amount < Decimal("0"):
            negative_fields.append(f"税前金额={rec.amount}")
        if rec.tax_amount is not None and rec.tax_amount < Decimal("0"):
            negative_fields.append(f"税额={rec.tax_amount}")

        combined_text = " ".join(
            part for part in (rec.raw_text, rec.invoice_type, rec.item_name, rec.remarks) if part
        )
        matched_keywords = [kw for kw in _RED_KEYWORDS if kw in combined_text]

        if negative_fields or matched_keywords:
            reasons: list[str] = []
            if negative_fields:
                reasons.append("存在负数金额（" + "，".join(negative_fields) + "）")
            if matched_keywords:
                reasons.append("文本包含关键字「" + "/".join(matched_keywords) + "」")
            issues.append(
                CheckIssue(
                    level="warning",
                    code="RED_INVOICE",
                    seqs=[rec.seq],
                    message=(
                        f"序号 {rec.seq} 疑似红字/冲红/作废发票：{'；'.join(reasons)}。"
                        f"请前往全国增值税发票查验平台核验：{OFFICIAL_VERIFY_URL}"
                    ),
                    suggestion=f"请到国家税务总局全国增值税发票查验平台（{OFFICIAL_VERIFY_URL}）免费查验发票状态，确认未作废/红冲",
                )
            )

    return issues


def check_cross_year(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when invoice issue year is earlier than the current calendar year."""
    del known
    ref_date = ctx.reference_date or date.today()
    issues: list[CheckIssue] = []

    for rec in records:
        if rec.issue_date is not None and rec.issue_date.year < ref_date.year:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="CROSS_YEAR",
                    seqs=[rec.seq],
                    message=(
                        f"序号 {rec.seq} 为跨年发票（开票日期 {rec.issue_date.isoformat()}，"
                        f"早于当前年份 {ref_date.year}）"
                    ),
                    suggestion="请确认财务是否允许跨年度发票报销",
                )
            )

    return issues


def check_overdue(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when invoice age exceeds max_age_days (default 365 days)."""
    del known
    ref_date = ctx.reference_date or date.today()
    max_age_days = ctx.max_age_days
    issues: list[CheckIssue] = []

    for rec in records:
        if rec.issue_date is None:
            continue
        age_days = (ref_date - rec.issue_date).days
        if age_days > max_age_days:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="OVERDUE",
                    seqs=[rec.seq],
                    message=(
                        f"序号 {rec.seq} 发票已超期（开票日期 {rec.issue_date.isoformat()}，"
                        f"距今 {age_days} 天，超过 {max_age_days} 天）"
                    ),
                    suggestion="请核实超期发票是否符合单位报销时效要求",
                )
            )

    return issues


def check_consecutive(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when multiple invoices from the same seller have consecutive invoice numbers."""
    del ctx, known
    issues: list[CheckIssue] = []
    seller_keys = build_seller_key_map(records)
    by_seller: dict[str, list[tuple[int, InvoiceRecord]]] = defaultdict(list)

    for idx, rec in enumerate(records):
        seller_key = seller_keys.get(idx)
        num = _norm_str(rec.invoice_number)
        if not seller_key or not num or not _DIGITS_ONLY_RE.match(num):
            continue
        by_seller[seller_key].append((int(num), rec))

    for _seller_key, entries in by_seller.items():
        if len(entries) < 2:
            continue
        entries.sort(key=lambda item: (item[0], item[1].seq))

        # Group entries by numeric value first to skip duplicate invoice numbers
        unique_nums: list[tuple[int, list[InvoiceRecord]]] = []
        for num_int, rec in entries:
            if unique_nums and unique_nums[-1][0] == num_int:
                unique_nums[-1][1].append(rec)
            else:
                unique_nums.append((num_int, [rec]))

        run: list[tuple[int, list[InvoiceRecord]]] = []
        for item in unique_nums:
            if not run or item[0] == run[-1][0] + 1:
                run.append(item)
            else:
                if len(run) >= 2:
                    _append_consecutive_issue(issues, run)
                run = [item]
        if len(run) >= 2:
            _append_consecutive_issue(issues, run)

    return issues


def _append_consecutive_issue(
    issues: list[CheckIssue],
    run: list[tuple[int, list[InvoiceRecord]]],
) -> None:
    seqs = [rec.seq for _num, recs in run for rec in recs]
    seller_display = run[0][1][0].seller_name or run[0][1][0].seller_tax_id or "同销方"
    issues.append(
        CheckIssue(
            level="warning",
            code="CONSECUTIVE",
            seqs=seqs,
            message=f"序号 {', '.join(map(str, seqs))} 同一销方（{seller_display}）发票连号，疑似拆单开票",
            suggestion="请核实是否存在拆分消费/拆单开票情况并补充业务说明",
        )
    )


def check_sum_mismatch(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when |total_with_tax - (amount + tax_amount)| > 0.01."""
    del ctx, known
    issues: list[CheckIssue] = []
    threshold = Decimal("0.01")

    for rec in records:
        if rec.amount is None or rec.tax_amount is None or rec.total_with_tax is None:
            continue
        expected = rec.amount + rec.tax_amount
        diff = abs(rec.total_with_tax - expected)
        if diff > threshold:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="SUM_MISMATCH",
                    seqs=[rec.seq],
                    message=(
                        f"序号 {rec.seq} 价税合计校验不一致：税前金额 {rec.amount:.2f} + "
                        f"税额 {rec.tax_amount:.2f} = {expected:.2f}，与价税合计 {rec.total_with_tax:.2f} "
                        f"相差 {diff:.2f}"
                    ),
                    suggestion="请核对发票原件上的金额、税额与价税合计，修正识别误差",
                )
            )

    return issues


def check_over_limit(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when total_with_tax exceeds ctx.max_amount (only active when max_amount is provided)."""
    del known
    if ctx.max_amount is None:
        return []

    issues: list[CheckIssue] = []
    for rec in records:
        if rec.total_with_tax is not None and rec.total_with_tax > ctx.max_amount:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="OVER_LIMIT",
                    seqs=[rec.seq],
                    message=(
                        f"序号 {rec.seq} 单张价税合计 ¥{rec.total_with_tax:.2f} "
                        f"超过设定限额 ¥{ctx.max_amount:.2f}"
                    ),
                    suggestion="请核对超额单据是否需要额外审批说明",
                )
            )

    return issues
