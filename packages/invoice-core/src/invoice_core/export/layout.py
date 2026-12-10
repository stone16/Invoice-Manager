"""Rasterize PDF originals into A4 JPEG pages and write bounded PDF volumes."""

from contextlib import closing
from math import isfinite
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps
import pypdfium2 as pdfium

from invoice_core.export.pdf import (
    CorruptSourceFileError,
    _A4_HEIGHT_PT,
    _A4_WIDTH_PT,
    _append_jpeg_bytes_page,
    _bounded_render_scale,
    _encode_jpeg,
)
from invoice_core.parsers.pdf_text import _PDFIUM_LOCK


def _pdf_images(path, max_width, max_height):
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(path)
    try:
        with _PDFIUM_LOCK:
            count = len(doc)
        if not count:
            raise CorruptSourceFileError("Empty PDF")
        for index in range(count):
            with _PDFIUM_LOCK:
                with closing(doc[index]) as page:
                    width, height = page.get_size()
                    if not all(isfinite(size) and size > 0 for size in (width, height)):
                        raise CorruptSourceFileError("Invalid PDF page dimensions")
                    target = max(max_width, max_height)
                    scale = _bounded_render_scale(width, height, target / max(width, height))
                    with closing(page.render(scale=scale)) as bitmap:
                        image = bitmap.to_pil().convert("RGB")
            with image:
                yield image
    finally:
        with _PDFIUM_LOCK:
            doc.close()


def write_print_volumes(
    sources: list[tuple[int, Path]], out: Path, *, layout: int, dpi: int, max_pages: int
) -> list[int]:
    """Write printable pages, returning sequence numbers with unreadable PDF pages."""
    width = round(_A4_WIDTH_PT * dpi / 72)
    height = round(_A4_HEIGHT_PT * dpi / 72)
    columns, rows = (2, 2) if layout == 4 else (1, layout)
    cell_width, cell_height = width // columns, height // rows
    margin = round(dpi / 5)
    slot = page_count = volume = 0
    document = None
    canvas = None
    failed = []

    def flush_page():
        nonlocal canvas, slot, document, page_count
        draw = ImageDraw.Draw(canvas)
        for row in range(1, rows):
            y = row * cell_height
            for x in range(margin, width - margin, 30):
                draw.line((x, y, min(x + 15, width - margin), y), fill="gray", width=2)
        if columns == 2:
            for y in range(margin, height - margin, 30):
                draw.line((cell_width, y, cell_width, min(y + 15, height - margin)), fill="gray", width=2)
        jpeg = _encode_jpeg(canvas, 85)
        canvas.close()
        canvas = None
        with _PDFIUM_LOCK:
            if document is None:
                document = pdfium.PdfDocument.new()
            _append_jpeg_bytes_page(document, pdfium, jpeg, _A4_WIDTH_PT, _A4_HEIGHT_PT)
        page_count += 1
        slot = 0

    def flush_volume():
        nonlocal document, volume, page_count
        volume += 1
        with _PDFIUM_LOCK:
            document.save(out / f"打印_{layout}合1_第{volume}卷.pdf")
            document.close()
        document = None
        page_count = 0

    try:
        for seq, path in sources:
            images = _pdf_images(path, cell_width, cell_height)
            try:
                while True:
                    try:
                        image = next(images, None)
                    except (pdfium.PdfiumError, CorruptSourceFileError, OSError, ValueError):
                        failed.append(seq)
                        break
                    if image is None:
                        break
                    target = (cell_width - 2 * margin, cell_height - 2 * margin)
                    normal = min(target[0] / image.width, target[1] / image.height)
                    rotated = min(target[0] / image.height, target[1] / image.width)
                    if rotated > normal:
                        with image.transpose(Image.Transpose.ROTATE_90) as turned:
                            fitted = ImageOps.contain(turned, target)
                    else:
                        fitted = ImageOps.contain(image, target)
                    if canvas is None:
                        canvas = Image.new("RGB", (width, height), "white")
                    with fitted:
                        pos = (
                            (slot % columns) * cell_width + (cell_width - fitted.width) // 2,
                            (slot // columns) * cell_height + (cell_height - fitted.height) // 2,
                        )
                        canvas.paste(fitted, pos)
                    slot += 1
                    if slot == layout:
                        flush_page()
                    if page_count == max_pages:
                        flush_volume()
            finally:
                images.close()
        if slot:
            flush_page()
        if document is not None:
            flush_volume()
    finally:
        if canvas is not None:
            canvas.close()
        if document is not None:
            with _PDFIUM_LOCK:
                document.close()
    return failed
