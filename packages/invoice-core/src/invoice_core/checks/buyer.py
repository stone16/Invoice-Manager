"""Buyer validation rules: BUYER_MISMATCH and PERSONAL_BUYER."""

from __future__ import annotations

import re
from typing import Sequence

from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger

_ORG_KEYWORDS = (
    "公司",
    "集团",
    "有限",
    "股份",
    "企业",
    "中心",
    "厂",
    "协会",
    "研究所",
    "研究院",
    "大学",
    "学院",
    "学校",
    "医院",
    "银行",
    "事务所",
    "工作室",
    "合作社",
    "委员会",
    "政府",
    "管理局",
    "财政局",
    "税务局",
    "局",
    "厅",
    "部",
    "院",
    "所",
    "店",
    "行",
    "馆",
    "站",
    "社",
    "团",
    "部",
    "ltd",
    "llc",
    "inc",
    "corp",
    "co.",
    "company",
)

_CJK_NAME_RE = re.compile(r"^[\u4e00-\u9fff·]{2,4}$")


def _norm_name(value: str | None) -> str:
    if not value:
        return ""
    text = value.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", text).strip().lower()


def _norm_tax_id(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", value).strip().upper()


def check_buyer_mismatch(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when an invoice's buyer name or tax ID differs from configured expectations."""
    del known
    expected_name = _norm_name(ctx.buyer_name)
    expected_tax = _norm_tax_id(ctx.buyer_tax_id)
    if not expected_name and not expected_tax:
        return []

    issues: list[CheckIssue] = []
    for rec in records:
        actual_name = _norm_name(rec.buyer_name)
        actual_tax = _norm_tax_id(rec.buyer_tax_id)

        reasons: list[str] = []
        if expected_name and actual_name and actual_name != expected_name:
            reasons.append(f"抬头不符（实际：{rec.buyer_name}，期望：{ctx.buyer_name}）")
        if expected_tax and actual_tax and actual_tax != expected_tax:
            reasons.append(f"税号不符（实际：{rec.buyer_tax_id}，期望：{ctx.buyer_tax_id}）")
        if expected_tax and not actual_tax and actual_name and (not expected_name or actual_name != expected_name):
            reasons.append(f"缺少购方税号（期望：{ctx.buyer_tax_id}）")

        if reasons:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="BUYER_MISMATCH",
                    seqs=[rec.seq],
                    message=f"序号 {rec.seq} 购方信息与报销抬头不一致：{'；'.join(reasons)}",
                    suggestion="请确认发票购方抬头与纳税人识别号是否与报销单位一致，必要时联系开票方重开",
                )
            )

    return issues


def check_personal_buyer(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Warn when an invoice appears to be issued to an individual rather than a company."""
    del ctx, known
    issues: list[CheckIssue] = []

    for rec in records:
        buyer_name = (rec.buyer_name or "").strip()
        buyer_tax_id = _norm_tax_id(rec.buyer_tax_id)
        if not buyer_name or buyer_tax_id:
            continue

        lowered = buyer_name.lower()
        is_org = any(kw in lowered for kw in _ORG_KEYWORDS)
        is_personal = "个人" in buyer_name or (not is_org and bool(_CJK_NAME_RE.match(buyer_name)))

        if is_personal:
            issues.append(
                CheckIssue(
                    level="warning",
                    code="PERSONAL_BUYER",
                    seqs=[rec.seq],
                    message=f"序号 {rec.seq} 购方抬头为「{buyer_name}」且无纳税人识别号，疑似个人抬头发票",
                    suggestion="请确认公司报销制度是否允许个人抬头发票，如不允许请更换为公司抬头",
                )
            )

    return issues
