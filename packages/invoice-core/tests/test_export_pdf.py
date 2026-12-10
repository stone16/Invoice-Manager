"""Unit tests for pypdfium2 + Pillow streaming merged PDF export."""

from io import BytesIO

import pypdfium2 as pdfium
import pytest
from PIL import Image

from invoice_core.export.pdf import (
    MAX_RENDER_PIXELS,
    CorruptSourceFileError,
    MergeSource,
    _bounded_render_scale,
    merge_sources_to_pdf,
)
from invoice_core.parsers.pdf_text import render_pdf_pages


def _make_solid_image_bytes(color: tuple[int, int, int], fmt: str, size: tuple[int, int] = (400, 300)) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_colored_pdf_bytes(colors: list[tuple[int, int, int]]) -> bytes:
    """Create a multi-page PDF with distinct solid-color pages using pypdfium2."""
    doc = pdfium.PdfDocument.new()
    try:
        for color in colors:
            jbuf = BytesIO()
            Image.new("RGB", (300, 400), color).save(jbuf, format="JPEG", quality=90)
            jbuf.seek(0)
            page = doc.new_page(300, 400)
            try:
                pimg = pdfium.PdfImage.new(doc)
                pimg.load_jpeg(jbuf, inline=True, autoclose=False)
                pimg.set_matrix(pdfium.PdfMatrix(300, 0, 0, 400, 0, 0))
                page.insert_obj(pimg)
                page.gen_content()
            finally:
                page.close()
        out = BytesIO()
        doc.save(out)
        return out.getvalue()
    finally:
        doc.close()


def test_merge_pdf_and_images_preserves_order_and_page_count():
    pdf_2pages = _make_colored_pdf_bytes([(220, 40, 40), (40, 200, 60)])  # red, green
    png_blue = _make_solid_image_bytes((40, 80, 220), "PNG", size=(500, 350))
    jpg_yellow = _make_solid_image_bytes((230, 210, 40), "JPEG", size=(350, 500))

    merged = merge_sources_to_pdf(
        [
            MergeSource(data=pdf_2pages, file_type="pdf", file_name="01_two_pages.pdf"),
            MergeSource(data=png_blue, file_type="png", file_name="02_blue.png"),
            MergeSource(data=jpg_yellow, file_type="jpg", file_name="03_yellow.jpg"),
        ],
        dpi=150,
        jpeg_quality=85,
    )

    assert merged.startswith(b"%PDF")
    rendered = render_pdf_pages(merged, dpi=72)
    assert len(rendered) == 4

    # Check center pixel dominant channel on each page to verify exact order
    p1 = rendered[0].getpixel((rendered[0].width // 2, rendered[0].height // 2))
    p2 = rendered[1].getpixel((rendered[1].width // 2, rendered[1].height // 2))
    p3 = rendered[2].getpixel((rendered[2].width // 2, rendered[2].height // 2))
    p4 = rendered[3].getpixel((rendered[3].width // 2, rendered[3].height // 2))

    assert p1[0] > 180 and p1[1] < 90  # red
    assert p2[1] > 160 and p2[0] < 90  # green
    assert p3[2] > 180 and p3[0] < 90  # blue
    assert p4[0] > 180 and p4[1] > 170 and p4[2] < 90  # yellow


def test_merge_rgba_png_handles_alpha_cleanly():
    buf = BytesIO()
    img = Image.new("RGBA", (300, 200), (20, 120, 220, 128))
    img.save(buf, format="PNG")
    merged = merge_sources_to_pdf([MergeSource(data=buf.getvalue(), file_type="png", file_name="alpha.png")])
    rendered = render_pdf_pages(merged, dpi=72)
    assert len(rendered) == 1
    assert rendered[0].mode == "RGB"


def test_merge_corrupt_or_missing_sources_raise_corrupt_source_file_error():
    with pytest.raises(CorruptSourceFileError):
        merge_sources_to_pdf([])

    with pytest.raises(CorruptSourceFileError) as exc_empty:
        merge_sources_to_pdf([MergeSource(data=b"", file_type="pdf", file_name="empty.pdf")])
    assert exc_empty.value.index == 0
    assert exc_empty.value.file_name == "empty.pdf"

    with pytest.raises(CorruptSourceFileError) as exc_pdf:
        merge_sources_to_pdf([MergeSource(data=b"not a valid pdf", file_type="pdf", file_name="bad.pdf")])
    assert exc_pdf.value.index == 0

    with pytest.raises(CorruptSourceFileError) as exc_img:
        merge_sources_to_pdf([MergeSource(data=b"not an image", file_type="jpg", file_name="bad.jpg")])
    assert exc_img.value.index == 0

    with pytest.raises(CorruptSourceFileError):
        merge_sources_to_pdf([MergeSource(data=b"hello", file_type="exe", file_name="bad.exe")])


def test_merge_decompression_bomb_and_page_load_failure_raise_corrupt_source(monkeypatch):
    valid_png = _make_solid_image_bytes((100, 120, 140), "PNG")

    def _raise_bomb(*_args, **_kwargs):
        raise Image.DecompressionBombError("image exceeds pixel limit")

    monkeypatch.setattr(Image, "open", _raise_bomb)
    with pytest.raises(CorruptSourceFileError) as exc_bomb:
        merge_sources_to_pdf([MergeSource(data=valid_png, file_type="png", file_name="bomb.png")])
    assert exc_bomb.value.index == 0
    assert exc_bomb.value.file_name == "bomb.png"

    # Huge MediaBox scale clamping protects against bitmap OOM
    clamped = _bounded_render_scale(20000.0, 20000.0, 200.0 / 72.0)
    assert (20000.0 * clamped) * (20000.0 * clamped) <= MAX_RENDER_PIXELS + 1

    # Corrupt page-tree access on src_pdf[page_idx] converts to CorruptSourceFileError
    class _BrokenPdfDoc:
        def __init__(self, _data):
            pass

        def __len__(self):
            return 1

        def __getitem__(self, _idx):
            raise RuntimeError("broken page tree")

        def close(self):
            pass

    real_new = pdfium.PdfDocument.new

    def _fake_pdf_doc(data):
        return _BrokenPdfDoc(data)

    _fake_pdf_doc.new = real_new  # type: ignore[attr-defined]
    monkeypatch.setattr(pdfium, "PdfDocument", _fake_pdf_doc)
    with pytest.raises(CorruptSourceFileError) as exc_page:
        merge_sources_to_pdf([MergeSource(data=b"%PDF-1.4 broken", file_type="pdf", file_name="tree.pdf")])
    assert exc_page.value.index == 0


def test_print_volume_reports_pdf_with_empty_visible_page(tmp_path):
    from invoice_core.export.layout import write_print_volumes

    source = tmp_path / "empty-visible-page.pdf"
    with pdfium.PdfDocument.new() as doc:
        page = doc.new_page(300, 400)
        page.set_cropbox(500, 500, 600, 600)
        page.close()
        doc.save(source)
    assert write_print_volumes([(3, source)], tmp_path, layout=1, dpi=200, max_pages=10) == [3]
    assert list(tmp_path.glob("*.pdf")) == [source]
