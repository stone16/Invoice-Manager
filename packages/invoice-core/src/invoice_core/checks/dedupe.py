"""Duplicate detection rules: DUP_FILE, DUP_NUMBER, DUP_OLD, DUP_FUZZY."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Sequence

from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger

_DIGITAL_20_RE = re.compile(r"^\d{20}$")


def _norm_str(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", value).strip()


def _norm_tax_id(value: str | None) -> str:
    return _norm_str(value).upper()


def _norm_format(value: str | None) -> str:
    fmt = _norm_str(value).upper()
    if fmt == "JPEG":
        return "JPG"
    return fmt


def _is_digital_20(invoice_number: str) -> bool:
    return bool(_DIGITAL_20_RE.match(invoice_number))


def _quantize_amount(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(Decimal("0.01"))


def build_seller_key_map(records: Sequence[InvoiceRecord]) -> dict[int, str]:
    """Resolve canonical seller keys so name-only records merge with same-name tax-ID records."""
    name_to_taxes: dict[str, set[str]] = defaultdict(set)
    for rec in records:
        name = _norm_str(rec.seller_name)
        tax = _norm_tax_id(rec.seller_tax_id)
        if name and tax:
            name_to_taxes[name].add(tax)

    canonical_tax_by_name = {
        name: next(iter(taxes))
        for name, taxes in name_to_taxes.items()
        if len(taxes) == 1
    }

    result: dict[int, str] = {}
    for idx, rec in enumerate(records):
        tax = _norm_tax_id(rec.seller_tax_id)
        name = _norm_str(rec.seller_name)
        if tax:
            result[idx] = f"tax:{tax}"
        elif name and name in canonical_tax_by_name:
            result[idx] = f"tax:{canonical_tax_by_name[name]}"
        elif name:
            result[idx] = f"name:{name}"
    return result


def check_dup_file(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Detect identical source files by SHA-256 hash within batch or against KnownLedger."""
    del ctx
    issues: list[CheckIssue] = []
    by_hash: dict[str, list[InvoiceRecord]] = defaultdict(list)
    known_sha = {k.strip().lower(): v for k, v in known.sha256.items() if k and k.strip()}

    for rec in records:
        digest = _norm_str(rec.file_sha256).lower()
        if not digest:
            continue
        by_hash[digest].append(rec)

    for digest, group in by_hash.items():
        if len(group) >= 2:
            seqs = [r.seq for r in group]
            issues.append(
                CheckIssue(
                    level="error",
                    code="DUP_FILE",
                    seqs=seqs,
                    message=f"序号 {', '.join(map(str, seqs))} 的原件文件内容完全相同（SHA-256 重复）",
                    suggestion="请移除重复上传的发票原件，仅保留一份",
                )
            )
        if digest in known_sha:
            label = known_sha[digest]
            for rec in group:
                issues.append(
                    CheckIssue(
                        level="error",
                        code="DUP_FILE",
                        seqs=[rec.seq],
                        message=f"序号 {rec.seq} 的原件文件与历史台账重复（{label}）",
                        suggestion="该文件已入库或已报销，请核实后移除重复单据",
                    )
                )

    return issues


def check_dup_number(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Detect duplicate 20-digit digital e-invoice numbers.

    By default (`ctx.allow_multi_format_same_number=False`), each InvoiceRecord is treated
    as a separate reimbursable entry so any repeated 20-digit invoice number is an error
    regardless of file format (prevents PDF + PNG double reimbursement).
    """
    issues: list[CheckIssue] = []
    by_key: dict[tuple[str, str], list[InvoiceRecord]] = defaultdict(list)
    known_nums = {_norm_str(k): v for k, v in known.numbers.items() if _norm_str(k)}

    for rec in records:
        num = _norm_str(rec.invoice_number)
        if not num or not _is_digital_20(num):
            continue
        fmt_key = _norm_format(rec.file_format) if ctx.allow_multi_format_same_number else ""
        by_key[(num, fmt_key)].append(rec)

        if num in known_nums:
            label = known_nums[num]
            issues.append(
                CheckIssue(
                    level="error",
                    code="DUP_NUMBER",
                    seqs=[rec.seq],
                    message=f"序号 {rec.seq} 的20位数电发票号码 {num} 与历史台账重复（{label}）",
                    suggestion="请核实该发票是否已提交报销，切勿重复报销",
                )
            )

    for (num, fmt_key), group in by_key.items():
        if len(group) >= 2:
            seqs = [r.seq for r in group]
            fmt_hint = f"（格式：{fmt_key}）" if fmt_key else ""
            issues.append(
                CheckIssue(
                    level="error",
                    code="DUP_NUMBER",
                    seqs=seqs,
                    message=f"序号 {', '.join(map(str, seqs))} 存在重复的20位数电发票号码 {num}{fmt_hint}",
                    suggestion="请核实并移除重复发票，同票号仅允许提交一次",
                )
            )

    return issues


def check_dup_old(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Detect suspected duplicates for legacy (non-20-digit) invoices via (number+code) or (number+seller_tax_id)."""
    del ctx
    issues: list[CheckIssue] = []
    by_num_code: dict[tuple[str, str], list[InvoiceRecord]] = defaultdict(list)
    by_num_seller: dict[tuple[str, str], list[InvoiceRecord]] = defaultdict(list)

    known_num_seller = {
        (_norm_str(k[0]), _norm_tax_id(k[1])): v
        for k, v in known.number_seller.items()
        if _norm_str(k[0]) and _norm_tax_id(k[1])
    }
    known_num_code = {
        (_norm_str(k[0]), _norm_str(k[1])): v
        for k, v in known.number_code.items()
        if _norm_str(k[0]) and _norm_str(k[1])
    }

    flagged_known_seqs: set[int] = set()

    for rec in records:
        num = _norm_str(rec.invoice_number)
        if not num or _is_digital_20(num):
            continue
        code = _norm_str(rec.invoice_code)
        seller_tax = _norm_tax_id(rec.seller_tax_id)

        if code:
            by_num_code[(num, code)].append(rec)
            if (num, code) in known_num_code and rec.seq not in flagged_known_seqs:
                flagged_known_seqs.add(rec.seq)
                label = known_num_code[(num, code)]
                issues.append(
                    CheckIssue(
                        level="warning",
                        code="DUP_OLD",
                        seqs=[rec.seq],
                        message=f"序号 {rec.seq} 旧版发票（号码 {num} / 代码 {code}）疑似与历史台账重复（{label}）",
                        suggestion="请人工核对发票代码、开票日期及原件，确认非重复报销",
                    )
                )

        if seller_tax:
            by_num_seller[(num, seller_tax)].append(rec)
            if (num, seller_tax) in known_num_seller and rec.seq not in flagged_known_seqs:
                flagged_known_seqs.add(rec.seq)
                label = known_num_seller[(num, seller_tax)]
                issues.append(
                    CheckIssue(
                        level="warning",
                        code="DUP_OLD",
                        seqs=[rec.seq],
                        message=f"序号 {rec.seq} 旧版发票（号码 {num} / 销方税号 {seller_tax}）疑似与历史台账重复（{label}）",
                        suggestion="请人工核对销方、日期及发票代码，确认非重复报销",
                    )
                )

    seen_seq_groups: set[tuple[int, ...]] = set()
    for (num, code), group in by_num_code.items():
        if len(group) >= 2:
            seqs = tuple(r.seq for r in group)
            seen_seq_groups.add(seqs)
            issues.append(
                CheckIssue(
                    level="warning",
                    code="DUP_OLD",
                    seqs=list(seqs),
                    message=f"序号 {', '.join(map(str, seqs))} 旧版发票号码 {num} 与代码 {code} 相同，疑似重复",
                    suggestion="请人工核对原件，确认是否为同一张发票重复提交",
                )
            )

    for (num, seller_tax), group in by_num_seller.items():
        if len(group) >= 2:
            seqs = tuple(r.seq for r in group)
            if seqs in seen_seq_groups:
                continue
            seen_seq_groups.add(seqs)
            issues.append(
                CheckIssue(
                    level="warning",
                    code="DUP_OLD",
                    seqs=list(seqs),
                    message=f"序号 {', '.join(map(str, seqs))} 旧版发票号码 {num} 与销方税号 {seller_tax} 相同，疑似重复",
                    suggestion="请人工核对原件，确认是否为同一张发票重复提交",
                )
            )

    return issues


def check_dup_fuzzy(
    records: Sequence[InvoiceRecord],
    ctx: CheckContext,
    known: KnownLedger,
) -> list[CheckIssue]:
    """Detect fuzzy duplicates: same seller (tax_id or matched name) + same issue_date + same total_with_tax."""
    del known
    issues: list[CheckIssue] = []
    seller_keys = build_seller_key_map(records)
    buckets: dict[tuple[str, str, Decimal], list[InvoiceRecord]] = defaultdict(list)

    for idx, rec in enumerate(records):
        seller_key = seller_keys.get(idx)
        total = _quantize_amount(rec.total_with_tax)
        if not seller_key or rec.issue_date is None or total is None:
            continue
        buckets[(seller_key, rec.issue_date.isoformat(), total)].append(rec)

    for (_seller_key, issue_date_str, total), group in buckets.items():
        if len(group) < 2:
            continue
        # Only exempt multi-format copies of the exact same 20-digit invoice when explicitly enabled
        if ctx.allow_multi_format_same_number:
            nums = {_norm_str(r.invoice_number) for r in group}
            fmts = [_norm_format(r.file_format) for r in group]
            if len(nums) == 1:
                only_num = next(iter(nums))
                if only_num and _is_digital_20(only_num) and len(set(fmts)) == len(fmts) and "" not in fmts:
                    continue

        seqs = [r.seq for r in group]
        seller_display = group[0].seller_name or group[0].seller_tax_id or _seller_key
        issues.append(
            CheckIssue(
                level="warning",
                code="DUP_FUZZY",
                seqs=seqs,
                message=(
                    f"序号 {', '.join(map(str, seqs))} 同销方（{seller_display}）、"
                    f"同开票日期（{issue_date_str}）、同价税合计（¥{total:.2f}），疑似重复提交"
                ),
                suggestion="请核实是否为电子票与截图/行程单重复提交，或确实为同日同额多笔消费",
            )
        )

    return issues
