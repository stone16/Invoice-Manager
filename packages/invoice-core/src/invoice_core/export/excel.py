"""3-sheet reimbursement Excel generator and pure-Python RMB Chinese uppercase converter."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from typing import Optional, Sequence

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from invoice_core.models import CheckIssue, InvoiceRecord

_CN_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_CN_SUB_UNITS = ("", "拾", "佰", "仟")
_CN_SEC_UNITS = ("", "万", "亿", "兆")

CATEGORIES: tuple[str, ...] = (
    "交通出行",
    "餐饮美食",
    "酒店住宿",
    "办公用品",
    "电子设备与耗材",
    "通讯与网络",
    "云服务与软件订阅",
    "快递物流",
    "会议与培训",
    "其他",
)

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "交通出行",
        (
            "打车",
            "网约车",
            "出租车",
            "客运",
            "铁路",
            "高铁",
            "动车",
            "火车",
            "航空",
            "机票",
            "运输服务",
            "高速",
            "通行费",
            "加油",
            "汽油",
            "柴油",
            "充电",
            "停车",
            "出行",
            "滴滴",
        ),
    ),
    ("餐饮美食", ("餐饮", "餐费", "饮食", "美食", "饭店", "酒楼", "咖啡", "茶饮", "食品", "工作餐", "外卖")),
    ("酒店住宿", ("住宿", "酒店", "宾馆", "旅馆", "民宿", "房费")),
    ("办公用品", ("办公用品", "文具", "纸品", "打印纸", "档案", "印章", "日用百货")),
    ("电子设备与耗材", ("电子设备", "电脑", "手机", "显示器", "键盘", "鼠标", "硒鼓", "墨盒", "耗材", "硬件", "数码")),
    ("通讯与网络", ("通讯", "通信", "电信", "移动", "联通", "宽带", "话费", "流量")),
    ("云服务与软件订阅", ("云服务", "云计算", "云主机", "服务器", "软件", "信息技术", "技术服务", "域名", "订阅", "SaaS")),
    ("快递物流", ("快递", "物流", "收派", "速运", "顺丰", "邮政", "货运", "配送")),
    ("会议与培训", ("会议", "会务", "培训", "教育", "课程", "咨询服务", "展览")),
)

DETAIL_HEADERS: tuple[str, ...] = (
    "序号",
    "发票类型",
    "异常预警",
    "开票日期",
    "分类",
    "货品/项目名称",
    "发票号码",
    "发票代码",
    "税前金额",
    "税额",
    "价税合计",
    "实报金额",
    "购方抬头",
    "购方税号",
    "销方抬头",
    "销方税号",
    "原件格式",
    "备注",
)

ISSUE_HEADERS: tuple[str, ...] = (
    "级别",
    "规则代码",
    "涉及序号",
    "说明",
    "建议处理",
)


def _four_digit_section_to_cn(section: int) -> str:
    """Convert an integer in 1..9999 into Chinese uppercase digits with sub-units."""
    parts: list[str] = []
    zero_pending = False
    for pos in range(3, -1, -1):
        digit = (section // (10**pos)) % 10
        if digit == 0:
            if parts:
                zero_pending = True
        else:
            if zero_pending:
                parts.append("零")
                zero_pending = False
            parts.append(_CN_DIGITS[digit] + _CN_SUB_UNITS[pos])
    return "".join(parts)


def amount_to_chinese_upper(amount: Decimal | int | str) -> str:
    """Convert a monetary amount to Chinese financial uppercase RMB string.

    Supports zero, exact yuan (整), jiao/fen decimals, 万/亿/兆 section carries,
    and negative amounts prefixed with 「负」.
    """
    value = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if quantized == Decimal("0.00"):
        return "零元整"

    prefix = "负" if quantized < Decimal("0") else ""
    abs_val = abs(quantized)
    total_cents = int((abs_val * 100).to_integral_value(rounding=ROUND_HALF_UP))
    yuan = total_cents // 100
    cents = total_cents % 100
    jiao = cents // 10
    fen = cents % 10

    int_str = ""
    if yuan > 0:
        sections: list[int] = []
        rem = yuan
        while rem > 0:
            sections.append(rem % 10000)
            rem //= 10000
        if len(sections) > len(_CN_SEC_UNITS):
            raise ValueError(f"Amount too large for Chinese uppercase conversion: {amount}")

        parts: list[str] = []
        need_zero = False
        for idx in range(len(sections) - 1, -1, -1):
            sec = sections[idx]
            if sec == 0:
                if parts:
                    need_zero = True
            else:
                if parts and (need_zero or sec < 1000):
                    parts.append("零")
                parts.append(_four_digit_section_to_cn(sec) + _CN_SEC_UNITS[idx])
                need_zero = False
        int_str = "".join(parts) + "元"

    if jiao == 0 and fen == 0:
        frac_str = "整"
    elif jiao > 0 and fen == 0:
        frac_str = f"{_CN_DIGITS[jiao]}角整"
    elif jiao == 0 and fen > 0:
        frac_str = (f"零{_CN_DIGITS[fen]}分") if yuan > 0 else f"{_CN_DIGITS[fen]}分"
    else:
        frac_str = f"{_CN_DIGITS[jiao]}角{_CN_DIGITS[fen]}分"

    return prefix + int_str + frac_str


def infer_category(record: InvoiceRecord) -> str:
    """Return record.category if set, otherwise infer one of the 10 standard categories."""
    if record.category and record.category.strip():
        return record.category.strip()
    haystack = f"{record.item_name or ''} {record.seller_name or ''}"
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return category
    return "其他"


def _safe_excel_text(value: Optional[str]) -> str:
    """Prevent spreadsheet formula injection on untrusted text cells."""
    if not value:
        return ""
    if value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _round_cents(value: Optional[Decimal]) -> Optional[Decimal]:
    if value is None:
        return None
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _to_float_or_blank(value: Optional[Decimal]) -> float | str:
    rounded = _round_cents(value)
    if rounded is None:
        return ""
    return float(rounded)


def _auto_fit_columns(ws, max_width: int = 48) -> None:
    for col_cells in ws.columns:
        col_letter = get_column_letter(col_cells[0].column)
        max_len = 0
        for cell in col_cells:
            val = cell.value
            if val is None:
                continue
            text = str(val)
            if text.startswith("="):
                continue
            # Approximate CJK wide character width as 2 columns
            width = sum(2 if ord(ch) > 127 else 1 for ch in text)
            if width > max_len:
                max_len = width
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 10), max_width)


def build_reimbursement_excel(
    records: Sequence[InvoiceRecord],
    issues: Sequence[CheckIssue] = (),
    *,
    title: str = "报销单",
    report_date: Optional[date] = None,
    set_name: Optional[str] = None,
) -> bytes:
    """Build a 3-sheet reimbursement Excel workbook (汇总 / 明细 / 问题清单)."""
    effective_date = report_date or date.today()

    wb = openpyxl.Workbook()
    ws_summary = wb.active
    ws_summary.title = "汇总"
    ws_detail = wb.create_sheet(title="明细")
    ws_issues = wb.create_sheet(title="问题清单")

    # Shared styles
    title_font = Font(size=16, bold=True)
    section_font = Font(size=11, bold=True)
    header_font = Font(bold=True)
    bold_font = Font(bold=True)
    note_font = Font(size=9, italic=True, color="666666")
    header_fill = PatternFill(start_color="F2F4F7", end_color="F2F4F7", fill_type="solid")
    total_fill = PatternFill(start_color="FFFBE6", end_color="FFFBE6", fill_type="solid")
    error_fill = PatternFill(start_color="FFF1F0", end_color="FFF1F0", fill_type="solid")
    warn_fill = PatternFill(start_color="FFF7E6", end_color="FFF7E6", fill_type="solid")
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    right_align = Alignment(horizontal="right", vertical="center")

    # Index issues by sequence number for Detail sheet alert column
    issues_by_seq: dict[int, list[str]] = defaultdict(list)
    for issue in issues:
        label = f"[{issue.level}] {issue.code}"
        for seq in issue.seqs:
            if label not in issues_by_seq[seq]:
                issues_by_seq[seq].append(label)

    # ---- Sheet 2: 明细 ----
    for col_idx, header in enumerate(DETAIL_HEADERS, start=1):
        cell = ws_detail.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = border
        cell.alignment = center

    category_stats: dict[str, list[Decimal | int]] = {}
    total_reimbursable = Decimal("0.00")

    for row_offset, rec in enumerate(records, start=2):
        category = infer_category(rec)
        reimb_raw = rec.reimbursable_amount if rec.reimbursable_amount is not None else rec.total_with_tax
        total_wt_rounded = _round_cents(rec.total_with_tax)
        reimb_rounded = _round_cents(reimb_raw)
        total_wt_dec = total_wt_rounded if total_wt_rounded is not None else Decimal("0.00")
        reimb_dec = reimb_rounded if reimb_rounded is not None else Decimal("0.00")
        total_reimbursable += reimb_dec

        if category not in category_stats:
            category_stats[category] = [0, Decimal("0.00"), Decimal("0.00")]
        category_stats[category][0] = int(category_stats[category][0]) + 1
        category_stats[category][1] = Decimal(category_stats[category][1]) + total_wt_dec
        category_stats[category][2] = Decimal(category_stats[category][2]) + reimb_dec

        alert_str = "; ".join(issues_by_seq.get(rec.seq, []))
        row_values = [
            rec.seq,
            _safe_excel_text(rec.invoice_type or "电子发票"),
            alert_str,
            rec.issue_date.isoformat() if rec.issue_date else "",
            _safe_excel_text(category),
            _safe_excel_text(rec.item_name),
            _safe_excel_text(rec.invoice_number),
            _safe_excel_text(rec.invoice_code),
            _to_float_or_blank(rec.amount),
            _to_float_or_blank(rec.tax_amount),
            _to_float_or_blank(total_wt_rounded),
            _to_float_or_blank(reimb_rounded),
            _safe_excel_text(rec.buyer_name),
            _safe_excel_text(rec.buyer_tax_id),
            _safe_excel_text(rec.seller_name),
            _safe_excel_text(rec.seller_tax_id),
            _safe_excel_text((rec.file_format or "").upper()),
            _safe_excel_text(rec.remarks),
        ]

        for col_idx, val in enumerate(row_values, start=1):
            cell = ws_detail.cell(row=row_offset, column=col_idx, value=val)
            cell.border = border
            if col_idx == 1:
                cell.alignment = center
            elif col_idx in (7, 8, 14, 16):
                cell.number_format = "@"
                cell.alignment = left_align
            elif col_idx in (9, 10, 11, 12):
                cell.number_format = "#,##0.00"
                cell.alignment = right_align
            else:
                cell.alignment = left_align

    last_data_row = len(records) + 1
    total_row = last_data_row + 1
    ws_detail.cell(row=total_row, column=1, value="合计").font = bold_font
    ws_detail.cell(row=total_row, column=1).alignment = center
    for col_idx in range(1, len(DETAIL_HEADERS) + 1):
        c = ws_detail.cell(row=total_row, column=col_idx)
        c.border = border
        c.fill = total_fill
        if col_idx in (9, 10, 11, 12):
            col_letter = get_column_letter(col_idx)
            c.value = f"=SUM({col_letter}2:{col_letter}{last_data_row})" if records else 0
            c.font = bold_font
            c.number_format = "#,##0.00"
            c.alignment = right_align

    # ---- Sheet 1: 汇总 ----
    ws_summary.merge_cells("A1:F1")
    title_cell = ws_summary["A1"]
    title_cell.value = _safe_excel_text(title)
    title_cell.font = title_font
    title_cell.alignment = center
    ws_summary.row_dimensions[1].height = 28

    meta_rows = [
        ("填报日期", effective_date.isoformat(), "共附单据", f"共附单据 {len(records)} 张", "报销集", _safe_excel_text(set_name or "")),
        ("报销人", "", "部门", "", "事由", ""),
    ]
    for r_idx, row_data in enumerate(meta_rows, start=3):
        for c_idx, val in enumerate(row_data, start=1):
            cell = ws_summary.cell(row=r_idx, column=c_idx, value=val)
            cell.border = border
            if c_idx in (1, 3, 5):
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = center
            else:
                cell.alignment = left_align

    # Category summary table
    cat_title_row = 6
    ws_summary.cell(row=cat_title_row, column=1, value="按科目/类型汇总").font = section_font

    cat_header_row = 7
    for c_idx, h in enumerate(("科目/类型", "单据张数", "价税合计（元）", "实报金额（元）"), start=1):
        cell = ws_summary.cell(row=cat_header_row, column=c_idx, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = border
        cell.alignment = center

    ordered_categories = [c for c in CATEGORIES if c in category_stats] + [
        c for c in sorted(category_stats.keys()) if c not in CATEGORIES
    ]

    cur_row = cat_header_row + 1
    if ordered_categories:
        for cat in ordered_categories:
            cnt, sum_total, sum_reimb = category_stats[cat]
            row_vals = [
                _safe_excel_text(cat),
                int(cnt),
                float(Decimal(sum_total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                float(Decimal(sum_reimb).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            ]
            for c_idx, val in enumerate(row_vals, start=1):
                cell = ws_summary.cell(row=cur_row, column=c_idx, value=val)
                cell.border = border
                if c_idx == 2:
                    cell.alignment = center
                elif c_idx in (3, 4):
                    cell.number_format = "#,##0.00"
                    cell.alignment = right_align
                else:
                    cell.alignment = left_align
            cur_row += 1
    else:
        for c_idx, val in enumerate(("无", 0, 0.0, 0.0), start=1):
            cell = ws_summary.cell(row=cur_row, column=c_idx, value=val)
            cell.border = border
        cur_row += 1

    # Totals block (with SUM formula referencing 明细!L2:L{last_data_row})
    total_lower_row = cur_row + 1
    ws_summary.cell(row=total_lower_row, column=1, value="实报合计（小写）").font = bold_font
    ws_summary.cell(row=total_lower_row, column=1).fill = total_fill
    ws_summary.cell(row=total_lower_row, column=1).border = border
    sum_formula_cell = ws_summary.cell(
        row=total_lower_row,
        column=2,
        value=f"=SUM(明细!L2:L{last_data_row})" if records else "=0",
    )
    sum_formula_cell.font = bold_font
    sum_formula_cell.fill = total_fill
    sum_formula_cell.border = border
    sum_formula_cell.number_format = "#,##0.00"
    sum_formula_cell.alignment = right_align
    for extra_col in (3, 4):
        c = ws_summary.cell(row=total_lower_row, column=extra_col, value="")
        c.fill = total_fill
        c.border = border

    total_upper_row = total_lower_row + 1
    ws_summary.cell(row=total_upper_row, column=1, value="实报合计（人民币大写）").font = bold_font
    ws_summary.cell(row=total_upper_row, column=1).fill = total_fill
    ws_summary.cell(row=total_upper_row, column=1).border = border
    ws_summary.merge_cells(start_row=total_upper_row, start_column=2, end_row=total_upper_row, end_column=4)
    upper_cell = ws_summary.cell(
        row=total_upper_row,
        column=2,
        value=amount_to_chinese_upper(total_reimbursable),
    )
    upper_cell.font = bold_font
    upper_cell.fill = total_fill
    upper_cell.alignment = left_align
    for extra_col in (2, 3, 4):
        ws_summary.cell(row=total_upper_row, column=extra_col).border = border

    note_row = total_upper_row + 1
    ws_summary.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=6)
    note_cell = ws_summary.cell(
        row=note_row,
        column=1,
        value="注：人民币大写于生成时计算；若手动修改「明细」中的实报金额，请人工复核大写金额。",
    )
    note_cell.font = note_font

    # Bottom 3-column signature block
    sig_row = note_row + 2
    sig_labels = [("填报人", 1, 2), ("财会审核", 3, 4), ("终审", 5, 6)]
    for label, label_col, val_col in sig_labels:
        lc = ws_summary.cell(row=sig_row, column=label_col, value=label)
        lc.font = header_font
        lc.fill = header_fill
        lc.border = border
        lc.alignment = center
        vc = ws_summary.cell(row=sig_row, column=val_col, value="")
        vc.border = border
    ws_summary.row_dimensions[sig_row].height = 26

    # ---- Sheet 3: 问题清单 ----
    for col_idx, header in enumerate(ISSUE_HEADERS, start=1):
        cell = ws_issues.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = border
        cell.alignment = center

    sorted_issues = sorted(
        issues,
        key=lambda item: (0 if item.level == "error" else 1, item.code, item.seqs),
    )
    for row_idx, issue in enumerate(sorted_issues, start=2):
        level_label = "错误 (error)" if issue.level == "error" else "警告 (warning)"
        seqs_str = ", ".join(str(s) for s in issue.seqs)
        row_vals = [
            level_label,
            issue.code,
            seqs_str,
            _safe_excel_text(issue.message),
            _safe_excel_text(issue.suggestion),
        ]
        fill = error_fill if issue.level == "error" else warn_fill
        for col_idx, val in enumerate(row_vals, start=1):
            cell = ws_issues.cell(row=row_idx, column=col_idx, value=val)
            cell.border = border
            cell.fill = fill
            cell.alignment = center if col_idx in (1, 2, 3) else left_align

    _auto_fit_columns(ws_summary)
    _auto_fit_columns(ws_detail)
    _auto_fit_columns(ws_issues)

    out = BytesIO()
    wb.save(out)
    return out.getvalue()
