"""Streaming merged PDF builder using pypdfium2 and Pillow (no PyMuPDF/reportlab/img2pdf)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from io import BytesIO
from typing import Sequence

from PIL import Image, ImageOps, UnidentifiedImageError

from invoice_core.parsers.pdf_text import _PDFIUM_LOCK

_SUPPORTED_IMAGE_TYPES = frozenset({"jpg", "jpeg", "png"})
_A4_WIDTH_PT = 595.0
_A4_HEIGHT_PT = 842.0
# Cap per-page rasterized pixel count (~25 MP => ~75 MB uncompressed RGB max) to prevent OOM
MAX_RENDER_PIXELS = 25_000_000


class CorruptSourceFileError(ValueError):
    """Raised when a source file is missing, empty, unsupported, or unreadable."""

    def __init__(self, message: str, *, index: int | None = None, file_name: str = "") -> None:
        super().__init__(message)
        self.index = index
        self.file_name = file_name


@dataclass(frozen=True)
class MergeSource:
    """Single source document (PDF or raster image) to merge into a multi-page PDF."""

    data: bytes
    file_type: str
    file_name: str = ""


def _image_to_rgb(img: Image.Image) -> Image.Image:
    """Apply EXIF orientation and flatten transparency onto white RGB background."""
    transposed = ImageOps.exif_transpose(img)
    if transposed.mode == "RGB":
        return transposed
    if transposed.mode in ("RGBA", "LA") or (
        transposed.mode == "P" and "transparency" in transposed.info
    ):
        rgba = transposed.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgba.close()
        if transposed is not img:
            transposed.close()
        return bg
    rgb = transposed.convert("RGB")
    if transposed is not img:
        transposed.close()
    return rgb


def _encode_jpeg(pil_image: Image.Image, jpeg_quality: int) -> bytes:
    """Encode an RGB PIL image to JPEG bytes outside the PDFium lock."""
    jpeg_buf = BytesIO()
    try:
        pil_image.save(jpeg_buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return jpeg_buf.getvalue()
    finally:
        jpeg_buf.close()


def _append_jpeg_bytes_page(
    out_doc,
    pdfium_mod,
    jpeg_bytes: bytes,
    width_pt: float,
    height_pt: float,
) -> None:
    """Append a pre-encoded JPEG buffer as a single PDF page (caller holds _PDFIUM_LOCK)."""
    jpeg_buf = BytesIO(jpeg_bytes)
    try:
        page = out_doc.new_page(width_pt, height_pt)
        try:
            image_obj = pdfium_mod.PdfImage.new(out_doc)
            image_obj.load_jpeg(jpeg_buf, inline=True, autoclose=False)
            image_obj.set_matrix(pdfium_mod.PdfMatrix(width_pt, 0, 0, height_pt, 0, 0))
            page.insert_obj(image_obj)
            page.gen_content()
        finally:
            page.close()
    finally:
        jpeg_buf.close()


def _bounded_render_scale(width_pt: float, height_pt: float, requested_scale: float) -> float:
    """Clamp render scale so a huge MediaBox cannot trigger an OOM bitmap allocation."""
    if width_pt <= 0 or height_pt <= 0:
        raise CorruptSourceFileError("PDF 页面尺寸无效")
    est_pixels = (width_pt * requested_scale) * (height_pt * requested_scale)
    if est_pixels <= MAX_RENDER_PIXELS:
        return requested_scale
    return math.sqrt(MAX_RENDER_PIXELS / (width_pt * height_pt))


def _image_page_size_pt(width_px: int, height_px: int, dpi: int) -> tuple[float, float]:
    """Compute PDF page dimensions in points for an image, fitting comfortably within A4 bounds."""
    if width_px <= 0 or height_px <= 0:
        raise CorruptSourceFileError("图像尺寸无效")
    w_pt = width_px * 72.0 / dpi
    h_pt = height_px * 72.0 / dpi
    max_w, max_h = (
        (_A4_HEIGHT_PT, _A4_WIDTH_PT) if width_px > height_px else (_A4_WIDTH_PT, _A4_HEIGHT_PT)
    )
    scale = min(max_w / w_pt, max_h / h_pt, 1.0)
    return w_pt * scale, h_pt * scale


def merge_sources_to_pdf(
    sources: Sequence[MergeSource],
    *,
    dpi: int = 200,
    jpeg_quality: int = 85,
) -> bytes:
    """Merge PDF and image sources in order into a single multi-page PDF.

    Each source page is rendered and streamed as a JPEG image object before releasing
    its bitmap and PIL image to keep peak memory bounded. `_PDFIUM_LOCK` is held only
    during individual PDFium calls (not during Pillow decoding or JPEG compression).
    """
    if not sources:
        raise CorruptSourceFileError("没有可合并的原件文件")
    if dpi <= 0:
        raise ValueError("dpi must be positive")
    if not (1 <= jpeg_quality <= 100):
        raise ValueError("jpeg_quality must be between 1 and 100")

    import pypdfium2 as pdfium

    requested_scale = dpi / 72.0

    with _PDFIUM_LOCK:
        out_doc = pdfium.PdfDocument.new()

    try:
        for idx, src in enumerate(sources):
            label = src.file_name or f"source#{idx + 1}"
            if not src.data:
                raise CorruptSourceFileError(
                    f"原件缺失或为空：{label}",
                    index=idx,
                    file_name=src.file_name,
                )

            ext = (src.file_type or "").strip().lower().lstrip(".")
            if ext == "pdf":
                with _PDFIUM_LOCK:
                    try:
                        src_pdf = pdfium.PdfDocument(src.data)
                    except Exception as exc:
                        raise CorruptSourceFileError(
                            f"PDF 原件损坏或无法解析：{label}",
                            index=idx,
                            file_name=src.file_name,
                        ) from exc

                try:
                    with _PDFIUM_LOCK:
                        try:
                            page_count = len(src_pdf)
                        except Exception as exc:
                            raise CorruptSourceFileError(
                                f"PDF 页数读取失败：{label}",
                                index=idx,
                                file_name=src.file_name,
                            ) from exc

                    if page_count == 0:
                        raise CorruptSourceFileError(
                            f"PDF 原件不包含任何页面：{label}",
                            index=idx,
                            file_name=src.file_name,
                        )

                    for page_idx in range(page_count):
                        pil_img = None
                        width_pt = 0.0
                        height_pt = 0.0

                        # Step A: Render a single PDF page under the lock and close bitmap/page immediately
                        with _PDFIUM_LOCK:
                            src_page = None
                            bitmap = None
                            try:
                                src_page = src_pdf[page_idx]
                                mediabox = src_page.get_mediabox(fallback_ok=False)
                                cropbox = src_page.get_cropbox(fallback_ok=False)
                                if (
                                    mediabox is not None
                                    and len(mediabox) == 4
                                    and mediabox[2] > mediabox[0]
                                    and mediabox[3] > mediabox[1]
                                    and cropbox is not None
                                    and cropbox != mediabox
                                ):
                                    src_page.set_cropbox(*mediabox)

                                raw_w, raw_h = src_page.get_size()
                                width_pt = float(raw_w)
                                height_pt = float(raw_h)
                                effective_scale = _bounded_render_scale(
                                    width_pt, height_pt, requested_scale
                                )
                                bitmap = src_page.render(scale=effective_scale)
                                pil_img = bitmap.to_pil().copy()
                            except CorruptSourceFileError:
                                raise
                            except Exception as exc:
                                raise CorruptSourceFileError(
                                    f"PDF 第 {page_idx + 1} 页渲染失败：{label}",
                                    index=idx,
                                    file_name=src.file_name,
                                ) from exc
                            finally:
                                if bitmap is not None:
                                    bitmap.close()
                                if src_page is not None:
                                    src_page.close()

                        # Step B: Convert RGB & encode JPEG outside the PDFium lock
                        try:
                            if pil_img.mode != "RGB":
                                rgb_img = pil_img.convert("RGB")
                                pil_img.close()
                                pil_img = rgb_img
                            jpeg_bytes = _encode_jpeg(pil_img, jpeg_quality)
                        finally:
                            if pil_img is not None:
                                pil_img.close()

                        # Step C: Append JPEG page to output PDF under the lock
                        with _PDFIUM_LOCK:
                            _append_jpeg_bytes_page(
                                out_doc, pdfium, jpeg_bytes, width_pt, height_pt
                            )
                finally:
                    with _PDFIUM_LOCK:
                        src_pdf.close()

            elif ext in _SUPPORTED_IMAGE_TYPES:
                raw_img = None
                rgb_img = None
                try:
                    raw_img = Image.open(BytesIO(src.data))
                    raw_img.load()
                    rgb_img = _image_to_rgb(raw_img)
                    # Cap extreme raster image dimensions to prevent excessive memory use
                    if rgb_img.width * rgb_img.height > MAX_RENDER_PIXELS:
                        shrink = math.sqrt(MAX_RENDER_PIXELS / (rgb_img.width * rgb_img.height))
                        resized = rgb_img.resize(
                            (max(1, int(rgb_img.width * shrink)), max(1, int(rgb_img.height * shrink))),
                            Image.Resampling.LANCZOS,
                        )
                        if rgb_img is not raw_img:
                            rgb_img.close()
                        rgb_img = resized
                    width_pt, height_pt = _image_page_size_pt(rgb_img.width, rgb_img.height, dpi)
                    jpeg_bytes = _encode_jpeg(rgb_img, jpeg_quality)
                except CorruptSourceFileError:
                    raise
                except (
                    UnidentifiedImageError,
                    Image.DecompressionBombError,
                    OSError,
                    ValueError,
                ) as exc:
                    raise CorruptSourceFileError(
                        f"图片原件损坏或无法读取：{label}",
                        index=idx,
                        file_name=src.file_name,
                    ) from exc
                finally:
                    if rgb_img is not None and rgb_img is not raw_img:
                        rgb_img.close()
                    if raw_img is not None:
                        raw_img.close()

                with _PDFIUM_LOCK:
                    _append_jpeg_bytes_page(out_doc, pdfium, jpeg_bytes, width_pt, height_pt)
            else:
                raise CorruptSourceFileError(
                    f"不支持的原件格式 ({ext or 'unknown'})：{label}",
                    index=idx,
                    file_name=src.file_name,
                )

        with _PDFIUM_LOCK:
            out_buf = BytesIO()
            out_doc.save(out_buf)
            return out_buf.getvalue()
    finally:
        with _PDFIUM_LOCK:
            out_doc.close()
