"""Unit tests for invoice_core check rules and KnownLedger cross-batch dedupe."""

from datetime import date
from decimal import Decimal

from invoice_core.checks import OFFICIAL_VERIFY_URL, REGISTRY, run_checks
from invoice_core.models import CheckContext, InvoiceRecord, KnownLedger

NUM_1 = "00000000000000000001"
NUM_2 = "00000000000000000002"
NUM_3 = "00000000000000000003"
BUYER_NAME = "示例买方科技有限公司"
BUYER_TAX = "TESTBUYER000000001"
SELLER_NAME = "示例卖方服务有限公司"
SELLER_TAX = "TESTSELLER00000001"


def _make_record(**overrides) -> InvoiceRecord:
    base = dict(
        seq=1,
        invoice_number=NUM_1,
        invoice_code=None,
        invoice_type="电子发票（普通发票）",
        issue_date=date(2026, 5, 10),
        buyer_name=BUYER_NAME,
        buyer_tax_id=BUYER_TAX,
        seller_name=SELLER_NAME,
        seller_tax_id=SELLER_TAX,
        item_name="信息技术服务*云主机租用费",
        amount=Decimal("100.00"),
        tax_amount=Decimal("6.00"),
        total_with_tax=Decimal("106.00"),
        file_name="demo_01.pdf",
        file_format="PDF",
        file_sha256="a" * 64,
        has_ocr_text=True,
    )
    base.update(overrides)
    return InvoiceRecord(**base)


def test_registry_contains_all_rules_and_clean_batch_passes():
    assert len(REGISTRY) == 13
    rec = _make_record()
    ctx = CheckContext(
        buyer_name=BUYER_NAME,
        buyer_tax_id=BUYER_TAX,
        reference_date=date(2026, 6, 1),
        max_age_days=365,
        max_amount=Decimal("500.00"),
    )
    issues = run_checks([rec], ctx=ctx)
    assert issues == []


def test_dup_file_in_batch_and_against_known_ledger():
    r1 = _make_record(seq=1, invoice_number=NUM_1, file_sha256="1" * 64)
    r2 = _make_record(seq=2, invoice_number=NUM_2, file_sha256="1" * 64)
    r3 = _make_record(seq=3, invoice_number=NUM_3, file_sha256="2" * 64)
    known = KnownLedger(sha256={"2" * 64: "历史报销集 #2026-04"})

    issues = run_checks([r1, r2, r3], ctx=CheckContext(reference_date=date(2026, 6, 1)), known=known)
    dup_file_issues = [i for i in issues if i.code == "DUP_FILE"]
    assert len(dup_file_issues) == 2
    assert all(i.level == "error" for i in dup_file_issues)
    assert {tuple(i.seqs) for i in dup_file_issues} == {(1, 2), (3,)}
    assert any("历史报销集 #2026-04" in i.message for i in dup_file_issues)


def test_dup_number_blocks_across_formats_by_default():
    """By default, PDF + PNG (or OFD + XML) with the same 20-digit number must block with DUP_NUMBER."""
    r_pdf = _make_record(seq=1, invoice_number=NUM_1, file_format="PDF", file_sha256="a" * 64)
    r_png = _make_record(seq=2, invoice_number=NUM_1, file_format="PNG", file_sha256="b" * 64)

    issues = run_checks(
        [r_pdf, r_png],
        ctx=CheckContext(reference_date=date(2026, 6, 1)),
    )
    dup_nums = [i for i in issues if i.code == "DUP_NUMBER"]
    assert len(dup_nums) == 1
    assert dup_nums[0].level == "error"
    assert dup_nums[0].seqs == [1, 2]
    fuzzy = [i for i in issues if i.code == "DUP_FUZZY"]
    assert len(fuzzy) == 1
    assert fuzzy[0].seqs == [1, 2]


def test_dup_number_allows_multi_format_only_when_explicitly_enabled():
    r_pdf1 = _make_record(seq=1, invoice_number=NUM_1, file_format="PDF", file_sha256="a" * 64)
    r_pdf2 = _make_record(seq=2, invoice_number=NUM_1, file_format="PDF", file_sha256="b" * 64)
    r_ofd = _make_record(seq=3, invoice_number=NUM_2, file_format="OFD", file_sha256="c" * 64)
    r_xml = _make_record(seq=4, invoice_number=NUM_2, file_format="XML", file_sha256="d" * 64)

    issues = run_checks(
        [r_pdf1, r_pdf2, r_ofd, r_xml],
        ctx=CheckContext(
            reference_date=date(2026, 6, 1),
            allow_multi_format_same_number=True,
        ),
    )
    dup_nums = [i for i in issues if i.code == "DUP_NUMBER"]
    assert len(dup_nums) == 1
    assert dup_nums[0].level == "error"
    assert dup_nums[0].seqs == [1, 2]
    fuzzy = [i for i in issues if i.code == "DUP_FUZZY" and set(i.seqs) == {3, 4}]
    assert fuzzy == []


def test_same_seller_name_with_one_missing_tax_id_merges_for_fuzzy_and_consecutive():
    r_with_tax = _make_record(
        seq=1,
        invoice_number="00000000000000002001",
        seller_name=SELLER_NAME,
        seller_tax_id=SELLER_TAX,
        file_sha256="a" * 64,
    )
    r_name_only = _make_record(
        seq=2,
        invoice_number="00000000000000002002",
        seller_name=SELLER_NAME,
        seller_tax_id=None,
        file_sha256="b" * 64,
    )
    issues = run_checks([r_with_tax, r_name_only], ctx=CheckContext(reference_date=date(2026, 6, 1)))
    codes = {i.code for i in issues}
    assert "DUP_FUZZY" in codes
    assert "CONSECUTIVE" in codes


def test_dup_number_against_known_ledger():
    rec = _make_record(seq=1, invoice_number=NUM_1, file_sha256="a" * 64)
    known = KnownLedger(numbers={NUM_1: "历史台账 #99"})
    issues = run_checks([rec], ctx=CheckContext(reference_date=date(2026, 6, 1)), known=known)
    dup_nums = [i for i in issues if i.code == "DUP_NUMBER"]
    assert len(dup_nums) == 1
    assert dup_nums[0].level == "error"
    assert dup_nums[0].seqs == [1]
    assert "历史台账 #99" in dup_nums[0].message


def test_dup_old_by_code_and_by_seller_and_known_ledger():
    r1 = _make_record(seq=1, invoice_number="12345678", invoice_code="011001900111", file_sha256="a" * 64)
    r2 = _make_record(
        seq=2,
        invoice_number="12345678",
        invoice_code="011001900111",
        seller_tax_id="TESTSELLER00000002",
        file_sha256="b" * 64,
    )
    r3 = _make_record(
        seq=3,
        invoice_number="87654321",
        invoice_code=None,
        seller_tax_id=SELLER_TAX,
        file_sha256="c" * 64,
    )
    known = KnownLedger(number_seller={("87654321", SELLER_TAX): "历史旧票 #10"})

    issues = run_checks([r1, r2, r3], ctx=CheckContext(reference_date=date(2026, 6, 1)), known=known)
    dup_old = [i for i in issues if i.code == "DUP_OLD"]
    assert len(dup_old) == 2
    assert all(i.level == "warning" for i in dup_old)
    assert {tuple(i.seqs) for i in dup_old} == {(1, 2), (3,)}


def test_dup_fuzzy_catches_same_seller_date_and_total_with_different_numbers():
    r1 = _make_record(seq=1, invoice_number=NUM_1, file_sha256="a" * 64)
    r2 = _make_record(seq=2, invoice_number=NUM_3, file_format="JPG", file_sha256="b" * 64)

    issues = run_checks([r1, r2], ctx=CheckContext(reference_date=date(2026, 6, 1)))
    fuzzy = [i for i in issues if i.code == "DUP_FUZZY"]
    assert len(fuzzy) == 1
    assert fuzzy[0].level == "warning"
    assert fuzzy[0].seqs == [1, 2]


def test_red_invoice_negative_and_keyword_and_official_url():
    r_neg = _make_record(
        seq=1,
        invoice_number=NUM_1,
        amount=Decimal("-100.00"),
        tax_amount=Decimal("-6.00"),
        total_with_tax=Decimal("-106.00"),
        file_sha256="a" * 64,
    )
    r_kw = _make_record(
        seq=2,
        invoice_number=NUM_2,
        raw_text="本发票已作废，请勿报销",
        file_sha256="b" * 64,
    )
    issues = run_checks([r_neg, r_kw], ctx=CheckContext(reference_date=date(2026, 6, 1)))
    red_issues = [i for i in issues if i.code == "RED_INVOICE"]
    assert len(red_issues) == 2
    assert all(i.level == "warning" for i in red_issues)
    assert all(OFFICIAL_VERIFY_URL in i.message for i in red_issues)


def test_buyer_mismatch_and_personal_buyer():
    r_wrong = _make_record(
        seq=1,
        invoice_number=NUM_1,
        buyer_name="其他演示公司",
        buyer_tax_id="TESTBUYER000000999",
        file_sha256="a" * 64,
    )
    r_person = _make_record(
        seq=2,
        invoice_number=NUM_2,
        buyer_name="个人",
        buyer_tax_id=None,
        file_sha256="b" * 64,
    )
    r_person_name = _make_record(
        seq=3,
        invoice_number=NUM_3,
        buyer_name="张三",
        buyer_tax_id=None,
        file_sha256="c" * 64,
    )
    ctx = CheckContext(
        buyer_name=BUYER_NAME,
        buyer_tax_id=BUYER_TAX,
        reference_date=date(2026, 6, 1),
    )
    issues = run_checks([r_wrong, r_person, r_person_name], ctx=ctx)
    mismatch = [i for i in issues if i.code == "BUYER_MISMATCH"]
    personal = [i for i in issues if i.code == "PERSONAL_BUYER"]
    assert {s for i in mismatch for s in i.seqs} == {1, 2, 3}
    assert {s for i in personal for s in i.seqs} == {2, 3}


def test_cross_year_overdue_consecutive_sum_mismatch_over_limit_and_missing_data():
    r_old = _make_record(
        seq=1,
        invoice_number="00000000000000001001",
        issue_date=date(2024, 12, 31),
        amount=Decimal("100.00"),
        tax_amount=Decimal("6.00"),
        total_with_tax=Decimal("106.05"),  # diff 0.05 > 0.01
        file_sha256="a" * 64,
    )
    r_consec = _make_record(
        seq=2,
        invoice_number="00000000000000001002",
        issue_date=date(2026, 5, 1),
        amount=Decimal("600.00"),
        tax_amount=Decimal("36.00"),
        total_with_tax=Decimal("636.00"),  # > max_amount 500
        file_sha256="b" * 64,
    )
    r_missing = _make_record(
        seq=3,
        invoice_number=None,
        issue_date=None,
        seller_name=None,
        seller_tax_id=None,
        total_with_tax=None,
        has_ocr_text=False,
        file_sha256="c" * 64,
    )

    ctx_no_limit = CheckContext(reference_date=date(2026, 6, 1), max_age_days=365, max_amount=None)
    issues_no_limit = run_checks([r_old, r_consec, r_missing], ctx=ctx_no_limit)
    codes_no_limit = {i.code for i in issues_no_limit}
    assert "CROSS_YEAR" in codes_no_limit
    assert "OVERDUE" in codes_no_limit
    assert "CONSECUTIVE" in codes_no_limit
    assert "SUM_MISMATCH" in codes_no_limit
    assert "MISSING_DATA" in codes_no_limit
    assert "OVER_LIMIT" not in codes_no_limit

    ctx_with_limit = CheckContext(
        reference_date=date(2026, 6, 1),
        max_age_days=365,
        max_amount=Decimal("500.00"),
    )
    issues_with_limit = run_checks([r_old, r_consec, r_missing], ctx=ctx_with_limit)
    over_limit = [i for i in issues_with_limit if i.code == "OVER_LIMIT"]
    assert len(over_limit) == 1
    assert over_limit[0].seqs == [2]
