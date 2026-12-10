"""Local, stateless invoice batch command."""

import argparse
from collections import defaultdict
from dataclasses import asdict, fields
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from string import Formatter
import sys
from tempfile import TemporaryDirectory
import warnings

from invoice_core.checks import REGISTRY, check_dup_file, check_dup_number, run_checks
from invoice_core.export.excel import CATEGORIES, build_reimbursement_excel, infer_category
from invoice_core.export.layout import write_print_volumes
from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord
from invoice_core.parsers.structured import (
    Budget, INVOICE_FORMATS, InvalidInput, digital_number, filename_extension, iter_invoices,
)

_DEFAULT_NAME = "{序号:02d}_{分类}_{金额}_{销方}_{日期}_{号后6位}"
_INPUT_EXTENSIONS = INVOICE_FORMATS | {"zip"}
_MONEY_FIELDS = {"amount", "tax_amount", "total_with_tax"}


def _record(source):
    values = {}
    for field in fields(InvoiceRecord):
        value = source.fields.get(field.name)
        if value is None:
            continue
        try:
            if field.name in _MONEY_FIELDS:
                value = Decimal(str(value))
                if not value.is_finite() or abs(value) >= Decimal("1e10"):
                    continue
            elif field.name == "issue_date":
                value = date.fromisoformat(value)
        except (ValueError, InvalidOperation):
            continue
        values[field.name] = value
    return InvoiceRecord(
        **values, file_name=source.name, file_format=source.format.upper(),
        file_sha256=sha256(source.data).hexdigest(), raw_text=source.text,
        has_ocr_text=bool(values or source.text),
    )


def _safe_component(value, limit=180):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", value).strip(" .")
    return value.encode("utf-8")[:limit].decode("utf-8", "ignore").rstrip(" .") or "_"


def _archive_name(record, original, template, width):
    if template is None:
        return f"{record.seq:0{width}d}_{_safe_component(Path(original.file_name).stem)}"
    values = {
        "序号": record.seq, "分类": record.category,
        "金额": f"{record.total_with_tax:.2f}" if record.total_with_tax is not None else "未知金额",
        "销方": record.seller_name or "未知销方",
        "日期": record.issue_date.isoformat() if record.issue_date else "未知日期",
        "号后6位": (record.invoice_number or "未知票号")[-6:],
    }
    if template == _DEFAULT_NAME:
        template = template.replace("02d", f"0{width}d")
    return _safe_component(template.format_map(values))


def _validate_template(template):
    if not (template.startswith("{序号:") or template.startswith("{序号}")):
        raise InvalidInput("Naming template must start with the sequence number")
    for _, name, spec, conversion in Formatter().parse(template):
        if name is None:
            continue
        if name not in {"序号", "分类", "金额", "销方", "日期", "号后6位"} or conversion:
            raise InvalidInput("Invalid naming template")
        if spec and (name != "序号" or not re.fullmatch(r"0?[1-9]d", spec)):
            raise InvalidInput("Invalid naming template")


def _inputs(paths, out):
    for path in paths:
        if path.is_symlink():
            raise InvalidInput("Invalid input path")
        if path.is_dir():
            if out.is_relative_to(path.resolve()):
                raise InvalidInput("Output must be outside input directories")
            for entry in sorted(path.iterdir()):
                if not entry.is_symlink() and entry.is_file() and filename_extension(entry.name) in _INPUT_EXTENSIONS:
                    yield entry
        elif path.is_file() and filename_extension(path.name) in _INPUT_EXTENSIONS:
            yield path
        else:
            raise InvalidInput("Invalid input path")


def _load_rules(path):
    if path is None:
        return None
    with path.open(encoding="utf-8") as stream:
        custom = json.load(stream)
    if not isinstance(custom, dict) or any(
        key not in CATEGORIES or not isinstance(words, list)
        or any(not isinstance(word, str) or not word.strip() for word in words)
        for key, words in custom.items()
    ):
        raise InvalidInput("Invalid category rules")
    return custom


def _category(record, custom_rules):
    if custom_rules is None:
        return infer_category(record)
    data = f"{record.item_name or ''} {record.seller_name or ''}"
    return next(
        (category for category in CATEGORIES if any(key in data for key in custom_rules.get(category, ()))),
        "其他",
    )


def _group(records, custom_rules):
    groups = defaultdict(list)
    numbers_by_hash = {}
    for record, path in records:
        number = digital_number({"invoice_number": record.invoice_number})
        key = numbers_by_hash.setdefault(record.file_sha256, ("number", number) if number else ("hash", record.file_sha256))
        groups[key].append((record, path))

    invoices = []
    for originals in groups.values():
        # Structured fields take precedence, then fill holes using the other originals.
        ranked = sorted(originals, key=lambda item: ("XML", "OFD", "PDF").index(item[0].file_format))
        primary = ranked[0][0]
        values = asdict(primary)
        for original, _ in ranked[1:]:
            for field, value in asdict(original).items():
                if values[field] is None:
                    values[field] = value
        combined = InvoiceRecord(**values)
        combined.category = _category(combined, custom_rules)
        combined.file_format = "/".join(sorted({original.file_format for original, _ in originals}))
        invoices.append((combined, originals))
    invoices.sort(key=lambda item: (
        CATEGORIES.index(item[0].category), item[0].issue_date or date.max,
        item[0].invoice_number or "", item[0].file_sha256,
    ))
    return invoices


def _batch(args, out, staging, inputs, custom):
    budget = Budget()
    originals = []
    issues = []
    rejected_inputs = []
    for path in inputs:
        start = len(originals)
        try:
            with path.open("rb") as stream:
                data = stream.read(budget.max_file_bytes + 1)
            for source in iter_invoices(path.name, data, budget):
                raw_path = staging / f"source-{len(originals)}"
                raw_path.write_bytes(source.data)
                originals.append((_record(source), raw_path))
        except InvalidInput:
            for _, raw_path in originals[start:]:
                raw_path.unlink()
            del originals[start:]
            issues.append(CheckIssue("error", "INVALID_INPUT", [], "文件格式无效或超出批次安全限额"))
            rejected_inputs.append(str(path))
            if budget.files > budget.max_files or budget.size > budget.max_bytes:
                break

    if not originals and not issues:
        issues.append(CheckIssue("error", "NO_INVOICES", [], "未找到支持的发票文件"))

    ctx = CheckContext(
        buyer_name=args.buyer, buyer_tax_id=args.buyer_tax_id, max_age_days=args.max_age_days,
        max_amount=args.max_amount, allow_multi_format_same_number=True,
    )
    groups = _group(originals, custom)
    records = []
    print_sources = []
    archive_details = []
    width = max(2, len(str(len(groups))))
    for seq, (record, sources) in enumerate(groups, 1):
        record.seq = seq
        records.append(record)
        directory = staging / "归档" / record.category
        directory.mkdir(parents=True, exist_ok=True)
        seen = set()
        printable = False
        for field in ("total_with_tax", "issue_date", "seller_tax_id"):
            candidates = {getattr(original, field) for original, _ in sources} - {None}
            if len(candidates) > 1:
                issues.append(CheckIssue("warning", "SOURCE_CONFLICT", [seq], "同票原件字段不一致，请核对原件"))
                break
        for original, raw_path in sources:
            original.seq = seq
            if original.file_sha256 in seen:
                raw_path.unlink()
                continue
            seen.add(original.file_sha256)
            base = _archive_name(record, original, args.name_template if args.rename else None, width)
            ext = original.file_format.lower()
            target = directory / f"{base}.{ext}"
            for suffix in range(2, len(sources) + 2):
                if not target.exists():
                    break
                target = directory / f"{base}_{suffix}.{ext}"
            raw_path.rename(target)
            archive_details.append({
                "seq": seq, "original": original.file_name, "archive": str(target.relative_to(staging)),
                "sha256": original.file_sha256,
            })
            if ext == "pdf" and not printable:
                print_sources.append((seq, target))
                printable = True
        if args.layout and not printable:
            issues.append(CheckIssue("warning", "PRINT_UNAVAILABLE", [seq], "无可打印的 PDF 原件"))

    duplicate_rules = (check_dup_file, check_dup_number)
    all_records = [record for record, _ in originals]
    issues.extend(run_checks(all_records, ctx, rules=(check_dup_file,)))
    distinct_files = {(record.file_format, record.file_sha256): record for record in all_records}
    issues.extend(run_checks(list(distinct_files.values()), ctx, rules=(check_dup_number,)))
    issues.extend(run_checks(records, ctx, rules=[rule for rule in REGISTRY if rule not in duplicate_rules]))
    if args.layout:
        for seq in write_print_volumes(
            print_sources, staging, layout=args.layout, dpi=args.dpi, max_pages=args.max_pages_per_file,
        ):
            issues.append(CheckIssue("warning", "PRINT_RENDER_FAILED", [seq], "PDF 原件含无法打印的页面"))

    (staging / "报销单.xlsx").write_bytes(build_reimbursement_excel(records, issues))
    (staging / "报告.json").write_text(json.dumps({
        "invoices": [asdict(record) for record in records],
        "issues": [asdict(issue) for issue in issues],
        "originals": archive_details,
        "rejected_inputs": rejected_inputs,
    }, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
    total = sum((record.total_with_tax for record in records if record.total_with_tax is not None), Decimal(0))
    return {
        "schema": "invoice-summary/1",
        "invoices": len(records),
        "files": len(originals),
        "total_with_tax": f"{total:.2f}",
        "errors": sum(issue.level == "error" for issue in issues),
        "warnings": sum(issue.level == "warning" for issue in issues),
        "needs_manual": sum(issue.code == "MISSING_DATA" for issue in issues),
        "issues": [{"level": issue.level, "code": issue.code, "seqs": issue.seqs} for issue in issues],
        "outputs": {"dir": str(out)},
    }


class _PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "invoice-cli: INVALID_ARGUMENT (use --help)\n")


def _parse_args(argv):
    parser = _PrivateParser(prog="invoice-cli")
    batch = parser.add_subparsers(dest="command", required=True).add_parser("batch")
    batch.add_argument("inputs", type=Path, nargs="+")
    batch.add_argument("--out", type=Path, required=True)
    batch.add_argument("--buyer")
    batch.add_argument("--buyer-tax-id")
    batch.add_argument("--max-age-days", type=int, default=365)
    batch.add_argument("--max-amount", type=Decimal)
    batch.add_argument("--layout", choices=("none", "1up", "2up", "3up", "4up"), default="2up")
    batch.add_argument("--dpi", type=int, choices=(150, 200, 300), default=200)
    batch.add_argument("--max-pages-per-file", type=int, default=100)
    batch.add_argument("--rename", action=argparse.BooleanOptionalAction, default=True)
    batch.add_argument("--name-template", default=_DEFAULT_NAME)
    batch.add_argument("--rules", type=Path)
    batch.add_argument("--summary-json", action="store_true")
    args = parser.parse_args(argv)
    args.layout = 0 if args.layout == "none" else int(args.layout[0])
    if not 1 <= args.max_pages_per_file <= 100 or args.max_age_days < 0:
        batch.error("Invalid limits")
    if args.max_amount is not None and (not args.max_amount.is_finite() or args.max_amount < 0):
        batch.error("Invalid max amount")
    return args


def main(argv=None):
    logging.disable(sys.maxsize)
    warnings.simplefilter("ignore")
    try:
        args = _parse_args(argv)
        _validate_template(args.name_template)
        out = args.out.resolve()
        inputs = list(_inputs(args.inputs, out))
        custom = _load_rules(args.rules)
        # An exclusive new output directory prevents overwriting a prior run or following
        # preexisting links when creating the staged report and archive.
        out.mkdir(parents=True)
        with TemporaryDirectory(prefix=".invoice-", dir=out) as work:
            staging = Path(work)
            summary = _batch(args, out, staging, inputs, custom)
            for entry in staging.iterdir():
                entry.rename(out / entry.name)
        if args.summary_json:
            print(json.dumps(summary, ensure_ascii=True))
        else:
            codes = ", ".join(sorted({issue["code"] for issue in summary["issues"]})) or "-"
            print(f'{summary["invoices"]} invoices; total {summary["total_with_tax"]}; {codes}; {out}')
        return 2 if summary["errors"] else 0
    except Exception:
        print("invoice-cli: RUN_FAILED", file=sys.stderr)
        return 1
