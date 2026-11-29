"""PDF text-layer extraction (pdfplumber) and page rendering (pypdfium2)."""

import logging
import re
import threading
from io import BytesIO
from typing import List, Optional

from PIL import Image

logger = logging.getLogger(__name__)

# PDFium is not thread-safe; serialize all pypdfium2 calls within the process.
_PDFIUM_LOCK = threading.Lock()


def extract_pdf_text_layer(pdf_data: bytes) -> tuple[str, bool]:
    """Try to extract embedded text from PDF using pdfplumber.

    pdfplumber is more robust than pdftotext for complex PDF structures,
    especially Chinese e-invoices which often have unusual text layouts.

    Args:
        pdf_data: Raw PDF bytes

    Returns:
        Tuple of (extracted_text, has_useful_text)
    """
    try:
        import pdfplumber

        all_text = []
        with pdfplumber.open(BytesIO(pdf_data)) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    all_text.append(text)

        combined_text = "\n".join(all_text)

        # Check if we got meaningful invoice data
        # Look for actual invoice content: numbers, dates, amounts
        has_invoice_number = bool(re.search(r'\d{10,20}', combined_text))  # Long number (invoice number)
        has_tax_id = bool(re.search(r'[A-Z0-9]{15,20}', combined_text))  # Tax ID pattern
        has_amount = bool(re.search(r'[¥￥]?\s*\d+\.\d{2}', combined_text))  # Currency amount
        has_keywords = any(kw in combined_text for kw in ['发票', '税', '金额', '合计', '购买方', '销售方'])

        # Consider useful if has invoice-like content
        has_useful = len(combined_text) > 100 and has_keywords and (has_invoice_number or has_tax_id or has_amount)

        if has_useful:
            logger.info(f"PDF text layer extraction successful (pdfplumber): {len(combined_text)} chars")
        else:
            logger.debug(f"PDF text extraction got {len(combined_text)} chars but no useful invoice data")

        return combined_text, has_useful

    except Exception as e:
        logger.warning(f"PDF text layer extraction failed: {e}")
        return "", False


def _clamp01(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def extract_pdf_field_bboxes(
    pdf_data: bytes,
    fields: dict[str, Optional[str]],
) -> dict[str, list[float]]:
    """Best-effort extraction of normalized [x0, y0, x1, y1] (0..1) bounding boxes on page 1.

    Uses pdfplumber word coordinates when an embedded text layer is present.
    Returns an empty dict when coordinates cannot be reliably extracted.
    """
    if not pdf_data or not fields:
        return {}

    target_keys = (
        "invoice_number",
        "issue_date",
        "buyer_name",
        "buyer_tax_id",
        "seller_name",
        "seller_tax_id",
        "item_name",
        "amount",
        "tax_amount",
        "total_with_tax",
    )

    try:
        import pdfplumber

        with pdfplumber.open(BytesIO(pdf_data)) as pdf:
            if not pdf.pages:
                return {}
            page = pdf.pages[0]
            width = float(page.width or 0)
            height = float(page.height or 0)
            if width <= 0 or height <= 0:
                return {}

            words = page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
            if not words:
                return {}

            # Group words into visual lines (tolerance ~4pt on top coordinate)
            sorted_words = sorted(words, key=lambda w: (round(float(w["top"]) / 4), float(w["x0"])))
            lines: list[dict] = []
            for w in sorted_words:
                top = float(w["top"])
                bottom = float(w["bottom"])
                x0 = float(w["x0"])
                x1 = float(w["x1"])
                txt = str(w.get("text") or "").strip()
                if not txt:
                    continue
                if lines and abs(lines[-1]["top"] - top) <= 4.5 and x0 >= lines[-1]["x1"] - 6:
                    # Only merge horizontally nearby words into the same segment (avoid spanning buyer+seller columns)
                    if x0 - lines[-1]["x1"] <= width * 0.08:
                        lines[-1]["text"] += txt
                        lines[-1]["x1"] = max(lines[-1]["x1"], x1)
                        lines[-1]["top"] = min(lines[-1]["top"], top)
                        lines[-1]["bottom"] = max(lines[-1]["bottom"], bottom)
                        continue
                lines.append({"text": txt, "x0": x0, "top": top, "x1": x1, "bottom": bottom})

            def _normalize_search(raw: str) -> str:
                return re.sub(r"[\s¥￥,，:：]+", "", raw).lower()

            def _candidates(key: str, raw_val: str) -> list[str]:
                val = raw_val.strip()
                if not val:
                    return []
                cands = [_normalize_search(val)]
                if key == "issue_date" and re.match(r"^\d{4}-\d{2}-\d{2}$", val):
                    y, m, d = val.split("-")
                    cands.append(f"{y}年{m}月{d}日")
                    cands.append(f"{y}年{int(m)}月{int(d)}日")
                if key in ("amount", "tax_amount", "total_with_tax"):
                    try:
                        num = float(val.replace(",", "").replace("¥", "").replace("￥", ""))
                        cands.append(f"{num:.2f}")
                    except ValueError:
                        pass
                if key == "item_name" and len(cands[0]) > 10:
                    cands.append(cands[0][:10])
                return [c for c in dict.fromkeys(cands) if len(c) >= 2]

            bboxes: dict[str, list[float]] = {}
            for key in target_keys:
                raw_val = fields.get(key)
                if raw_val is None:
                    continue
                val_str = str(raw_val).strip()
                if not val_str:
                    continue
                cands = _candidates(key, val_str)
                if not cands:
                    continue

                matched_box = None
                # Prefer exact/substring match in compact line segments first
                for seg in lines:
                    norm_seg = _normalize_search(seg["text"])
                    if any(c in norm_seg for c in cands):
                        # Disambiguate buyer vs seller if both halves contain similar label
                        if key in ("buyer_name", "buyer_tax_id") and seg["x0"] > width * 0.55:
                            continue
                        if key in ("seller_name", "seller_tax_id") and seg["x1"] < width * 0.45:
                            continue
                        matched_box = seg
                        break

                if matched_box is None:
                    # Fallback without side preference
                    for seg in lines:
                        norm_seg = _normalize_search(seg["text"])
                        if any(c in norm_seg for c in cands):
                            matched_box = seg
                            break

                if matched_box is not None:
                    pad_x = 0.005
                    pad_y = 0.006
                    bboxes[key] = [
                        _clamp01(matched_box["x0"] / width - pad_x),
                        _clamp01(matched_box["top"] / height - pad_y),
                        _clamp01(matched_box["x1"] / width + pad_x),
                        _clamp01(matched_box["bottom"] / height + pad_y),
                    ]

            return bboxes
    except Exception as e:
        logger.debug("PDF field bbox extraction skipped: %s", e)
        return {}


def render_pdf_pages(
    pdf_data: bytes,
    dpi: int = 300,
    first_page: Optional[int] = None,
    last_page: Optional[int] = None,
) -> List[Image.Image]:
    """Render PDF pages to RGB PIL Images using pypdfium2.

    Args:
        pdf_data: Raw PDF bytes
        dpi: Rendering resolution in dots per inch (default 300)
        first_page: Optional 1-based inclusive start page
        last_page: Optional 1-based inclusive end page

    Returns:
        List of rendered PIL.Image.Image instances in RGB mode
    """
    import pypdfium2 as pdfium

    scale = dpi / 72.0
    images: List[Image.Image] = []
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(pdf_data)
        try:
            total_pages = len(pdf)
            if total_pages == 0:
                return images

            start_idx = max(0, (first_page - 1) if first_page is not None else 0)
            end_idx = min(total_pages, last_page if last_page is not None else total_pages)

            for idx in range(start_idx, end_idx):
                page = pdf[idx]
                bitmap = None
                try:
                    # Align CropBox with MediaBox to match pdftoppm/pdf2image default geometry.
                    mediabox = page.get_mediabox(fallback_ok=False)
                    cropbox = page.get_cropbox(fallback_ok=False)
                    if (
                        mediabox is not None
                        and len(mediabox) == 4
                        and mediabox[2] > mediabox[0]
                        and mediabox[3] > mediabox[1]
                        and cropbox is not None
                        and cropbox != mediabox
                    ):
                        page.set_cropbox(*mediabox)

                    bitmap = page.render(scale=scale)
                    pil_image = bitmap.to_pil()
                    if pil_image.mode != "RGB":
                        pil_image = pil_image.convert("RGB")
                    else:
                        pil_image = pil_image.copy()
                    images.append(pil_image)
                finally:
                    if bitmap is not None:
                        bitmap.close()
                    page.close()
        finally:
            pdf.close()

    return images
