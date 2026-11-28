"""Tests for pdf_text extraction (pdfplumber via BytesIO) and pypdfium2 rendering."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
from typing import Optional

from PIL import Image
import pytest

from invoice_core.parsers.pdf_text import extract_pdf_text_layer, render_pdf_pages

SYNTH_INV_NUM_1 = "0" * 16 + "0001"


def _build_synthetic_pdf(
    pages: list[list[str]],
    page_rects: Optional[list[tuple[float, float, float, float, float, float, float]]] = None,
    cropbox: Optional[tuple[int, int, int, int]] = None,
) -> bytes:
    """Build a minimal valid multi-page PDF with an embedded ToUnicode text layer."""
    unique_chars: list[str] = []
    char_to_byte: dict[str, int] = {}
    for page_lines in pages:
        for line in page_lines:
            for ch in line:
                if ch not in char_to_byte:
                    code = len(unique_chars) + 1
                    assert code < 255
                    char_to_byte[ch] = code
                    unique_chars.append(ch)

    bfchar_lines = [f"<{char_to_byte[ch]:02X}> <{ord(ch):04X}>" for ch in unique_chars]
    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Demo) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Demo-UCS def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<01> <FE>\n"
        "endcodespacerange\n"
        f"{len(bfchar_lines)} beginbfchar\n"
        + "\n".join(bfchar_lines)
        + "\nendbfchar\n"
        "endcmap\n"
        "CMapName currentdict /CMap defineresource pop\n"
        "end\n"
        "end\n"
    ).encode("ascii")

    # Object IDs:
    # 1: Catalog, 2: Pages, 3: Font, 4: ToUnicode CMap
    # For each page i: (5 + 2*i) = Page, (6 + 2*i) = Content stream
    page_obj_ids = [5 + 2 * i for i in range(len(pages))]
    kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_ids)

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids_str}] /Count {len(pages)} >>".encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 4 0 R >>",
        b"<< /Length " + str(len(cmap)).encode("ascii") + b" >>\nstream\n" + cmap + b"endstream",
    ]

    for idx, page_lines in enumerate(pages):
        content_id = 6 + 2 * idx
        content_ops: list[str] = []
        if page_rects is not None and idx < len(page_rects):
            r, g, b, x, y_rect, w, h = page_rects[idx]
            content_ops.append(f"{r} {g} {b} rg {x} {y_rect} {w} {h} re f")
        content_ops.extend(["BT", "/F1 12 Tf"])
        y = 750
        for line in page_lines:
            hex_str = "".join(f"{char_to_byte[ch]:02X}" for ch in line)
            content_ops.append(f"1 0 0 1 50 {y} Tm <{hex_str}> Tj")
            y -= 18
        content_ops.append("ET")
        content_stream = ("\n".join(content_ops) + "\n").encode("ascii")

        cropbox_entry = (
            f" /CropBox [{cropbox[0]} {cropbox[1]} {cropbox[2]} {cropbox[3]}]"
            if cropbox is not None
            else ""
        )
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842]{cropbox_entry} "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        objects.append(
            b"<< /Length " + str(len(content_stream)).encode("ascii") + b" >>\nstream\n" + content_stream + b"endstream"
        )

    buf = BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj_num, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.write(obj)
        buf.write(b"\nendobj\n")

    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def test_extract_pdf_text_layer_invoice_snapshot():
    lines = [
        "电子发票（普通发票）",
        f"发票号码：{SYNTH_INV_NUM_1}",
        "开票日期：2025年11月05日",
        "购买方名称：示例买方科技有限公司",
        "统一社会信用代码：TESTBUYER000000001",
        "销售方名称：示例卖方服务有限公司",
        "统一社会信用代码：TESTSELLER00000001",
        "价税合计（小写）¥1060.00",
        "备注：这是一份用于确定性快照验证的合成电子发票文本层样本数据。",
    ]
    pdf_bytes = _build_synthetic_pdf([lines])
    extracted, has_useful = extract_pdf_text_layer(pdf_bytes)

    assert has_useful is True
    assert extracted == "\n".join(lines)


def test_extract_pdf_text_layer_short_non_invoice():
    pdf_bytes = _build_synthetic_pdf([["Hello World", "Short doc"]])
    extracted, has_useful = extract_pdf_text_layer(pdf_bytes)

    assert has_useful is False
    assert extracted == "Hello World\nShort doc"


def test_extract_pdf_text_layer_invalid_bytes_returns_empty():
    extracted, has_useful = extract_pdf_text_layer(b"not a valid pdf")
    assert extracted == ""
    assert has_useful is False


def test_render_pdf_pages_all_and_range():
    page_rects = [
        (0.1, 0.2, 0.85, 40, 620, 140, 100),  # Page 1: blue marker top-left
        (0.85, 0.15, 0.15, 360, 140, 160, 120),  # Page 2: red marker bottom-right
    ]
    pdf_bytes = _build_synthetic_pdf([["Page 1"], ["Page 2"]], page_rects=page_rects)

    all_images = render_pdf_pages(pdf_bytes, dpi=72)
    assert len(all_images) == 2
    for img in all_images:
        assert isinstance(img, Image.Image)
        assert img.mode == "RGB"
        assert img.size == (595, 842)
        # Ensure rendered output is not a blank white page
        assert img.convert("L").getextrema()[0] < 255

    page1_bytes = all_images[0].tobytes()
    page2_bytes = all_images[1].tobytes()
    assert page1_bytes != page2_bytes

    first_only = render_pdf_pages(pdf_bytes, dpi=144, first_page=1, last_page=1)
    assert len(first_only) == 1
    assert first_only[0].mode == "RGB"
    assert first_only[0].size == (1190, 1684)
    assert first_only[0].convert("L").getextrema()[0] < 255

    second_only = render_pdf_pages(pdf_bytes, dpi=72, first_page=2, last_page=2)
    assert len(second_only) == 1
    assert second_only[0].size == (595, 842)
    assert second_only[0].tobytes() == page2_bytes
    assert second_only[0].tobytes() != page1_bytes


def test_render_pdf_pages_invalid_bytes_raises():
    with pytest.raises(Exception):
        render_pdf_pages(b"not-a-pdf")


def test_render_pdf_pages_aligns_cropbox_to_mediabox():
    # Marker placed outside narrow CropBox [0, 0, 300, 400], inside MediaBox [0, 0, 595, 842]
    pdf_bytes = _build_synthetic_pdf(
        [["CropBox Test"]],
        page_rects=[(0.0, 0.5, 0.2, 380, 520, 120, 120)],
        cropbox=(0, 0, 300, 400),
    )

    images = render_pdf_pages(pdf_bytes, dpi=72)
    assert len(images) == 1
    assert images[0].mode == "RGB"
    assert images[0].size == (595, 842)
    # In top-left PIL coordinates at 72dpi, PDF rect (380..500, 520..640) maps to (380..500, 202..322)
    assert images[0].getpixel((440, 260)) != (255, 255, 255)


def test_render_pdf_pages_concurrent_thread_safety():
    page_rects = [
        (0.1, 0.2, 0.85, 50, 650, 120, 90),
        (0.85, 0.15, 0.15, 220, 400, 130, 100),
        (0.1, 0.7, 0.2, 380, 120, 140, 110),
    ]
    pdf_bytes = _build_synthetic_pdf(
        [["Page 1"], ["Page 2"], ["Page 3"]],
        page_rects=page_rects,
    )

    baseline_images = render_pdf_pages(pdf_bytes, dpi=100)
    assert len(baseline_images) == 3
    baseline_signature = [
        (img.mode, img.size, hashlib.sha256(img.tobytes()).hexdigest())
        for img in baseline_images
    ]
    assert len({sig[2] for sig in baseline_signature}) == 3

    def _render_once() -> list[tuple[str, tuple[int, int], str]]:
        imgs = render_pdf_pages(pdf_bytes, dpi=100)
        return [
            (img.mode, img.size, hashlib.sha256(img.tobytes()).hexdigest())
            for img in imgs
        ]

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_render_once) for _ in range(48)]
        results = [future.result() for future in futures]

    assert len(results) == 48
    for sig in results:
        assert sig == baseline_signature
