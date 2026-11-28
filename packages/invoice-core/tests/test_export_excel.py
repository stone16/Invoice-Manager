"""Unit tests for RMB Chinese uppercase conversion and 3-sheet reimbursement Excel generation."""

from datetime import date
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest

from invoice_core.export.excel import (
    DETAIL_HEADERS,
    ISSUE_HEADERS,
    amount_to_chinese_upper,
    build_reimbursement_excel,
)
from invoice_core.models import CheckIssue, InvoiceRecord


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (Decimal("0"), "零元整"),
        (Decimal("0.00"), "零元整"),
        (Decimal("0.05"), "伍分"),
        (Decimal("0.50"), "伍角整"),
        (Decimal("0.56"), "伍角陆分"),
        (Decimal("1.00"), "壹元整"),
        (Decimal("1.05"), "壹元零伍分"),
        (Decimal("1.50"), "壹元伍角整"),
        (Decimal("1.56"), "壹元伍角陆分"),
        (Decimal("10.00"), "壹拾元整"),
        (Decimal("100.00"), "壹佰元整"),
        (Decimal("101.00"), "壹佰零壹元整"),
        (Decimal("1001.00"), "壹仟零壹元整"),
        (Decimal("1010.00"), "壹仟零壹拾元整"),
        (Decimal("10000.00"), "壹万元整"),
        (Decimal("10001.00"), "壹万零壹元整"),
        (Decimal("10100.00"), "壹万零壹佰元整"),
        (Decimal("11000.00"), "壹万壹仟元整"),
        (Decimal("100000.00"), "壹拾万元整"),
        (Decimal("100000000.00"), "壹亿元整"),
        (Decimal("100000001.00"), "壹亿零壹元整"),
        (Decimal("100010000.00"), "壹亿零壹万元整"),
        (Decimal("101000000.00"), "壹亿零壹佰万元整"),
        (Decimal("100001000.00"), "壹亿零壹仟元整"),
        (Decimal("123456789.05"), "壹亿贰仟叁佰肆拾伍万陆仟柒佰捌拾玖元零伍分"),
        (Decimal("-106.00"), "负壹佰零陆元整"),
        (Decimal("-0.05"), "负伍分"),
        (Decimal("-10001.50"), "负壹万零壹元伍角整"),
    ],
)
def test_amount_to_chinese_upper_edge_cases(amount: Decimal, expected: str):
    assert amount_to_chinese_upper(amount) == expected


def test_build_reimbursement_excel_three_sheets_content():
    records = [
        InvoiceRecord(
            seq=1,
            invoice_number="00000000000000000001",
            invoice_code="012345678901",
            invoice_type="电子发票（普通发票）",
            issue_date=date(2026, 5, 1),
            buyer_name="示例买方科技有限公司",
            buyer_tax_id="TESTBUYER000000001",
            seller_name="示例餐饮服务有限公司",
            seller_tax_id="TESTSELLER00000001",
            item_name="餐饮服务*工作餐",
            amount=Decimal("200.00"),
            tax_amount=Decimal("12.00"),
            total_with_tax=Decimal("212.00"),
            file_format="PDF",
        ),
        InvoiceRecord(
            seq=2,
            invoice_number="00000000000000000002",
            invoice_type="电子发票（普通发票）",
            issue_date=date(2026, 5, 2),
            buyer_name="示例买方科技有限公司",
            buyer_tax_id="TESTBUYER000000001",
            seller_name="示例云服务科技有限公司",
            seller_tax_id="TESTSELLER00000002",
            item_name="信息技术服务*云主机租用费",
            amount=Decimal("1000.00"),
            tax_amount=Decimal("60.00"),
            total_with_tax=Decimal("1060.00"),
            file_format="PDF",
        ),
    ]
    issues = [
        CheckIssue(
            level="warning",
            code="CROSS_YEAR",
            seqs=[1],
            message="序号 1 为跨年发票",
            suggestion="请确认是否允许跨年报销",
        )
    ]

    xlsx_bytes = build_reimbursement_excel(
        records,
        issues,
        report_date=date(2026, 5, 20),
        set_name="2026-05 差旅报销",
    )

    wb = openpyxl.load_workbook(BytesIO(xlsx_bytes), data_only=False)
    assert wb.sheetnames == ["汇总", "明细", "问题清单"]

    ws_sum = wb["汇总"]
    assert ws_sum["A1"].value == "报销单"
    summary_values = [
        cell.value
        for row in ws_sum.iter_rows(values_only=False)
        for cell in row
        if cell.value is not None
    ]
    assert "2026-05-20" in summary_values
    assert "共附单据 2 张" in summary_values
    assert "报销人" in summary_values
    assert "部门" in summary_values
    assert "事由" in summary_values
    assert "=SUM(明细!L2:L3)" in summary_values
    assert amount_to_chinese_upper(Decimal("1272.00")) in summary_values
    assert "填报人" in summary_values
    assert "财会审核" in summary_values
    assert "终审" in summary_values

    ws_detail = wb["明细"]
    detail_headers = tuple(ws_detail.cell(row=1, column=i).value for i in range(1, len(DETAIL_HEADERS) + 1))
    assert detail_headers == DETAIL_HEADERS
    assert ws_detail.cell(row=2, column=1).value == 1
    assert ws_detail.cell(row=2, column=3).value == "[warning] CROSS_YEAR"
    assert ws_detail.cell(row=2, column=5).value == "餐饮美食"
    assert ws_detail.cell(row=2, column=7).value == "00000000000000000001"
    assert ws_detail.cell(row=2, column=11).value == pytest.approx(212.00)
    assert ws_detail.cell(row=2, column=12).value == pytest.approx(212.00)
    assert ws_detail.cell(row=3, column=5).value == "云服务与软件订阅"
    assert ws_detail.cell(row=4, column=1).value == "合计"
    assert ws_detail.cell(row=4, column=11).value == "=SUM(K2:K3)"
    assert ws_detail.cell(row=4, column=12).value == "=SUM(L2:L3)"

    ws_issues = wb["问题清单"]
    issue_headers = tuple(ws_issues.cell(row=1, column=i).value for i in range(1, len(ISSUE_HEADERS) + 1))
    assert issue_headers == ISSUE_HEADERS
    assert ws_issues.cell(row=2, column=2).value == "CROSS_YEAR"
    assert ws_issues.cell(row=2, column=3).value == "1"
    assert ws_issues.cell(row=2, column=4).value == "序号 1 为跨年发票"


def test_excel_rounds_sub_cent_reimbursable_before_summing_and_escapes_summary_formulas():
    records = [
        InvoiceRecord(
            seq=1,
            invoice_number="00000000000000000001",
            issue_date=date(2026, 5, 1),
            category="=SUM(A1:A2)",
            total_with_tax=Decimal("10.004"),
            reimbursable_amount=Decimal("10.004"),
            file_format="PDF",
        ),
        InvoiceRecord(
            seq=2,
            invoice_number="00000000000000000002",
            issue_date=date(2026, 5, 2),
            category="=SUM(A1:A2)",
            total_with_tax=Decimal("10.004"),
            reimbursable_amount=Decimal("10.004"),
            file_format="PDF",
        ),
    ]

    xlsx_bytes = build_reimbursement_excel(records, title="=1+1", report_date=date(2026, 5, 20))
    wb = openpyxl.load_workbook(BytesIO(xlsx_bytes), data_only=False)
    ws_sum = wb["汇总"]

    # Title and category must be escaped text, never formulas
    assert ws_sum["A1"].data_type == "s"
    assert ws_sum["A1"].value == "'=1+1"
    assert ws_sum.cell(row=8, column=1).data_type == "s"
    assert ws_sum.cell(row=8, column=1).value == "'=SUM(A1:A2)"

    # Each line rounds to 10.00 -> total is 20.00 (贰拾元整), NOT 20.01
    assert ws_sum.cell(row=8, column=4).value == pytest.approx(20.00)
    summary_vals = [c.value for row in ws_sum.iter_rows() for c in row if c.value is not None]
    assert "贰拾元整" in summary_vals
