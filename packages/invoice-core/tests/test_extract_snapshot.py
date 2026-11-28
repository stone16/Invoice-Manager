"""Baseline snapshot tests for FieldExtractor (recorded verbatim from c1ca829)."""

from invoice_core.extract import FieldExtractor, get_field_extractor

SYNTH_INV_NUM_1 = "0" * 16 + "0001"
SYNTH_INV_NUM_2 = "0" * 16 + "0002"


def _line(text: str, x: float, y: float, width: float = 200, height: float = 12) -> dict:
    return {
        "text": text,
        "min_x": x,
        "max_x": x + width,
        "min_y": y,
        "max_y": y + height,
        "center_x": x + width / 2,
        "center_y": y + height / 2,
    }


def test_get_field_extractor_singleton():
    first = get_field_extractor()
    second = get_field_extractor()
    assert isinstance(first, FieldExtractor)
    assert first is second


def test_extract_cn_standard_text_snapshot():
    text = (
        "电子发票（普通发票）\n"
        "发票代码：012345678901\n"
        f"发票号码：{SYNTH_INV_NUM_1}\n"
        "开票日期：2025年11月05日\n"
        "购买方信息\n"
        "名称：示例 买方 科技有限公司\n"
        "统一社会信用代码/纳税人识别号：TESTBUYER000000001\n"
        "*信息技术服务*云主机租用费\n"
        "税率：6%\n"
        "合计 ¥1,000.00 ¥60.00\n"
        "价税合计（小写）¥1,060.00\n"
        "销售方信息\n"
        "名称：示例 卖方 服务有限公司\n"
        "统一社会信用代码/纳税人识别号：TESTSELLER00000001\n"
        "开票人：张三\n"
    )
    assert FieldExtractor().extract_fields(text) == {
        "invoice_number": SYNTH_INV_NUM_1,
        "invoice_code": "012345678901",
        "issue_date": "2025-11-05",
        "buyer_name": "示例买方科技有限公司",
        "buyer_tax_id": "TESTBUYER000000001",
        "seller_name": "示例卖方服务有限公司",
        "seller_tax_id": "TESTSELLER00000001",
        "item_name": "信息技术服务*云主机租用费",
        "total_with_tax": "1060.00",
        "amount": "1000.00",
        "tax_amount": "60.00",
        "tax_rate": "6%",
    }


def test_extract_cn_spaced_inline_text_snapshot():
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_INV_NUM_2}\n"
        "开票日期：2025-12-01\n"
        "购 名称：示例买方科技有限公司 销 名称：示例卖方服务有限公司分公司\n"
        "买 售\n"
        "方 方\n"
        "信 统一社会信用代码/纳税人识别号：123456789012345 "
        "信 统一社会信用代码/纳税人识别号：DEMOSELLER00000001\n"
        "*餐饮服务*工作餐\n"
        "金额\n免税\n"
        "金额 ¥200.00 税额 ¥0.00\n"
        "小写）￥200.00\n"
    )
    assert FieldExtractor().extract_fields(text) == {
        "invoice_number": SYNTH_INV_NUM_2,
        "invoice_code": None,
        "issue_date": "2025-12-01",
        "buyer_name": "示例买方科技有限公司",
        "buyer_tax_id": "123456789012345",
        "seller_name": "示例卖方服务有限公司分公司",
        "seller_tax_id": "DEMOSELLER00000001",
        "item_name": "餐饮服务*工作餐",
        "total_with_tax": "200.00",
        "amount": "200.00",
        "tax_amount": "0.00",
        "tax_rate": "免税",
    }


def test_extract_cn_ocr_lines_spaced_snapshot():
    lines = [
        _line("电子发票（普通发票）", x=100, y=0),
        _line("购 名称：示例买方科技有限公司", x=10, y=20),
        _line("统一社会信用代码/纳税人识别号：123456789012345", x=10, y=34),
        _line("销 名称：示例卖方服务有限公司分公司", x=10, y=80),
        _line("统一社会信用代码/纳税人识别号：DEMOSELLER00000001", x=10, y=94),
        _line("价税合计（小写）¥520.50", x=10, y=120),
    ]
    text = "\n".join(line["text"] for line in lines)
    assert FieldExtractor().extract_fields(text, lines) == {
        "invoice_number": None,
        "invoice_code": None,
        "issue_date": None,
        "buyer_name": "示例买方科技有限公司",
        "buyer_tax_id": "123456789012345",
        "seller_name": "示例卖方服务有限公司分公司",
        "seller_tax_id": "DEMOSELLER00000001",
        "item_name": None,
        "total_with_tax": "520.50",
        "amount": None,
        "tax_amount": None,
        "tax_rate": None,
    }


def test_extract_cn_ocr_lines_swap_reversed_snapshot():
    lines = [
        _line("发票", x=10, y=0),
        _line("销售方", x=10, y=20),
        _line("名称：示例卖方有限公司", x=10, y=32),
        _line("税号：DEMOSELLER00000001", x=10, y=44),
        _line("购买方", x=10, y=100),
        _line("名称：示例买方有限公司", x=10, y=112),
        _line("税号：DEMOBUYER000000001", x=10, y=124),
    ]
    text = "\n".join(line["text"] for line in lines)
    assert FieldExtractor().extract_fields(text, lines) == {
        "invoice_number": None,
        "invoice_code": None,
        "issue_date": None,
        "buyer_name": "示例买方有限公司",
        "buyer_tax_id": "DEMOBUYER000000001",
        "seller_name": "示例卖方有限公司",
        "seller_tax_id": "DEMOSELLER00000001",
        "item_name": None,
        "total_with_tax": None,
        "amount": None,
        "tax_amount": None,
        "tax_rate": None,
    }


def test_extract_cn_fallback_no_labels_snapshot():
    text = (
        "电子发票\n"
        "名称：甲测试有限公司\n"
        "纳税人识别号：123456789012345\n"
        "名称：乙演示股份公司\n"
        "纳税人识别号：DEMOSELLER00000001\n"
        "价税合计（小写）¥88.80\n"
    )
    assert FieldExtractor().extract_fields(text) == {
        "invoice_number": None,
        "invoice_code": None,
        "issue_date": None,
        "buyer_name": "甲测试有限公司",
        "buyer_tax_id": "123456789012345",
        "seller_name": "乙演示股份公司",
        "seller_tax_id": "DEMOSELLER00000001",
        "item_name": None,
        "total_with_tax": "88.80",
        "amount": None,
        "tax_amount": None,
        "tax_rate": None,
    }


def test_extract_cn_red_invoice_preserves_negative_amounts():
    """M2-C: red-ink negative invoice amounts retain their leading minus sign."""
    text = (
        "电子发票（普通发票）\n"
        f"发票号码：{SYNTH_INV_NUM_1}\n"
        "开票日期：2025年11月09日\n"
        "购买方\n名称：示例买方有限公司\n"
        "销售方\n名称：示例卖方有限公司\n"
        "合计 ¥-100.00 ¥-6.00\n"
        "价税合计（小写）¥-106.00\n"
    )
    assert FieldExtractor().extract_fields(text) == {
        "invoice_number": SYNTH_INV_NUM_1,
        "invoice_code": None,
        "issue_date": "2025-11-09",
        "buyer_name": "示例买方有限公司",
        "buyer_tax_id": None,
        "seller_name": "示例卖方有限公司",
        "seller_tax_id": None,
        "item_name": None,
        "total_with_tax": "-106.00",
        "amount": "-100.00",
        "tax_amount": "-6.00",
        "tax_rate": None,
    }


def test_extract_en_invoice_text_snapshot():
    text = (
        "INVOICE\n"
        "#INV-2025-001\n"
        "Acme Services LLC\n"
        "Date: August 13, 2025\n"
        "Bill To:\n"
        "Demo Buyer Inc\n"
        "123 Main St\n"
        "Subtotal: $1,200.00\n"
        "Total: $1,320.00\n"
    )
    assert FieldExtractor().extract_fields(text) == {
        "invoice_number": "INV-2025-001",
        "issue_date": "2025-08-13",
        "buyer_name": "Demo Buyer Inc",
        "seller_name": "Acme Services LLC\nDate",
        "total_with_tax": "1320.00",
        "amount": "1200.00",
    }
