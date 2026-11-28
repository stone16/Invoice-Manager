"""Completeness validation rule: MISSING_DATA."""

from __future__ import annotations

from typing import Sequence

from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger


def check_missing_data(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when critical invoice fields are missing or an image has no OCR text."""
    del ctx, known
    issues: list[CheckIssue] = []

    for rec in records:
        missing: list[str] = []
        if not (rec.invoice_number and rec.invoice_number.strip()):
            missing.append("发票号码")
        if rec.total_with_tax is None:
            missing.append("价税合计")
        if rec.issue_date is None:
            missing.append("开票日期")
        if not (rec.seller_name and rec.seller_name.strip()) and not (
            rec.seller_tax_id and rec.seller_tax_id.strip()
        ):
            missing.append("销方信息")
        if not rec.has_ocr_text:
            missing.append("图片未完成OCR识别")

        if missing:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="MISSING_DATA",
                    seqs=[rec.seq],
                    message=f"序号 {rec.seq} 缺少关键信息：{'、'.join(missing)}",
                    suggestion="请核对原件并人工补全缺失字段后再提交报销",
                )
            )

    return issues
