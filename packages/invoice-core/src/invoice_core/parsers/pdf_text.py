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
