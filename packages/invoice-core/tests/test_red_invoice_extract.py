"""Tests for extracting negative amounts from red-ink (冲红/销项负数) invoices."""

from invoice_core.extract import FieldExtractor

SYNTH_RED_NUM_1 = "00000000000000000901"
SYNTH_RED_NUM_2 = "00000000000000000902"


def test_red_invoice_sign_after_currency_symbol():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_RED_NUM_1}\n"
        "开票日期：2026年03月15日\n"
        "购买方信息\n"
        "名称：示例买方科技有限公司\n"
        "统一社会信用代码/纳税人识别号：TESTBUYER000000001\n"
        "销售方信息\n"
        "名称：示例卖方服务有限公司\n"
        "统一社会信用代码/纳税人识别号：TESTSELLER00000001\n"
        "*信息技术服务*技术服务费\n"
        "税率：6%\n"
        "合计 ¥-1,000.00 ¥-60.00\n"
        "价税合计（小写）¥-1,060.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-1000.00"
    assert fields["tax_amount"] == "-60.00"
    assert fields["total_with_tax"] == "-1060.00"


def test_red_invoice_sign_before_currency_symbol():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_RED_NUM_2}\n"
        "开票日期：2026-04-02\n"
        "购买方\n名称：示例买方科技有限公司\n"
        "销售方\n名称：示例卖方服务有限公司\n"
        "合计 -¥500.00 -¥30.00\n"
        "价税合计（小写）-￥530.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-500.00"
    assert fields["tax_amount"] == "-30.00"
    assert fields["total_with_tax"] == "-530.00"


def test_red_invoice_fullwidth_minus_normalized():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_RED_NUM_1}\n"
        "开票日期：2026年05月20日\n"
        "购买方\n名称：示例买方科技有限公司\n"
        "销售方\n名称：示例卖方服务有限公司\n"
        "金额 ￥－1,234.56 税额 ￥－74.07\n"
        "价税合计（小写）￥－1,308.63\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-1234.56"
    assert fields["tax_amount"] == "-74.07"
    assert fields["total_with_tax"] == "-1308.63"


def test_red_invoice_without_currency_symbol_on_amount_and_tax():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_RED_NUM_2}\n"
        "开票日期：2026-06-01\n"
        "购买方\n名称：示例买方科技有限公司\n"
        "销售方\n名称：示例卖方服务有限公司\n"
        "金额 －200.00 税额 －12.00\n"
        "小写）¥ -212.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-200.00"
    assert fields["tax_amount"] == "-12.00"
    assert fields["total_with_tax"] == "-212.00"


def test_red_invoice_zero_tax_and_negative_amount():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_RED_NUM_1}\n"
        "开票日期：2026-06-10\n"
        "购买方\n名称：示例买方科技有限公司\n"
        "销售方\n名称：示例卖方服务有限公司\n"
        "金额 ¥-200.00 税额 ¥0.00\n"
        "价税合计（小写）¥-200.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-200.00"
    assert fields["tax_amount"] == "0.00"
    assert fields["total_with_tax"] == "-200.00"


def test_english_credit_note_negative_amounts():
    text = (
        "INVOICE\n"
        "#CN-2026-001\n"
        "Demo Vendor LLC\n"
        "Date: May 10, 2026\n"
        "Bill To:\n"
        "Demo Buyer Inc\n"
        "Subtotal: -$120.00\n"
        "Balance Due: $-132.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "-120.00"
    assert fields["total_with_tax"] == "-132.00"


def test_english_positive_total_does_not_match_subtotal():
    text = (
        "INVOICE\n"
        "#INV-2026-100\n"
        "Demo Vendor LLC\n"
        "Date: May 12, 2026\n"
        "Bill To:\n"
        "Demo Buyer Inc\n"
        "Subtotal: $100.00\n"
        "Total: $106.00\n"
    )
    fields = FieldExtractor().extract_fields(text)
    assert fields["amount"] == "100.00"
    assert fields["total_with_tax"] == "106.00"
