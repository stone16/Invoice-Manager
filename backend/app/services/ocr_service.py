"""OCR processing service for invoice images using PaddleOCR."""

import logging
import threading
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from invoice_core.extract import FieldExtractor, get_field_extractor
from invoice_core.parsers.pdf_text import extract_pdf_text_layer, render_pdf_pages

logger = logging.getLogger(__name__)

# Thread lock for singleton initialization
_ocr_lock = threading.Lock()


class OCRService:
    """Handles OCR processing for invoice images using PaddleOCR."""

    def __init__(self):
        self._ocr = None
        self._init_lock = threading.Lock()

    def _engine(self, offline):
        # PaddleOCR 2.7 downloads missing weights on first use. Fail closed on
        # local-only work, including manual retries of imported originals.
        if offline and self._ocr is None:
            root = Path.home() / ".paddleocr/whl"
            models = ("det/ch/ch_PP-OCRv4_det_infer", "rec/ch/ch_PP-OCRv4_rec_infer",
                      "cls/ch_ppocr_mobile_v2.0_cls_infer")
            if not all((root / model / file).is_file() for model in models
                       for file in ("inference.pdmodel", "inference.pdiparams")):
                raise RuntimeError("Local OCR weights unavailable")
        return self.ocr

    @property
    def ocr(self):
        """Lazy-load PaddleOCR instance (thread-safe)."""
        if self._ocr is None:
            with self._init_lock:
                # Double-check after acquiring lock
                if self._ocr is None:
                    from paddleocr import PaddleOCR
                    import logging as log_module
                    # Suppress PaddleOCR logging
                    log_module.getLogger('ppocr').setLevel(log_module.WARNING)
                    log_module.getLogger('paddlex').setLevel(log_module.WARNING)
                    logger.info("Initializing PaddleOCR...")
                    self._ocr = PaddleOCR(
                        use_angle_cls=True,
                        lang='ch',
                    )
                    logger.info("PaddleOCR initialized successfully")
        return self._ocr

    def _extract_text_from_result(self, result) -> Tuple[List[str], List[float], List[Dict[str, Any]]]:
        """Extract text, confidences, and line metadata from OCR result (v2.x API)."""
        text_lines: List[str] = []
        confidences: List[float] = []
        line_items: List[Dict[str, Any]] = []

        if not result:
            return text_lines, confidences, line_items

        # PaddleOCR v2.x returns list of [bbox, (text, confidence)]
        for item in result:
            if isinstance(item, list) and len(item) >= 2:
                bbox = item[0]
                if isinstance(item[1], tuple) and len(item[1]) >= 2:
                    text, confidence = item[1]
                    if not text:
                        continue

                    conf_score = confidence * 100 if confidence <= 1.0 else confidence
                    text_lines.append(text)
                    confidences.append(conf_score)

                    if isinstance(bbox, list) and len(bbox) >= 4:
                        xs = [point[0] for point in bbox if isinstance(point, (list, tuple)) and len(point) >= 2]
                        ys = [point[1] for point in bbox if isinstance(point, (list, tuple)) and len(point) >= 2]
                        if xs and ys:
                            min_x = min(xs)
                            max_x = max(xs)
                            min_y = min(ys)
                            max_y = max(ys)
                            line_items.append({
                                "text": text,
                                "confidence": conf_score,
                                "bbox": bbox,
                                "min_x": min_x,
                                "max_x": max_x,
                                "min_y": min_y,
                                "max_y": max_y,
                                "center_x": (min_x + max_x) / 2,
                                "center_y": (min_y + max_y) / 2,
                            })

        return text_lines, confidences, line_items

    def _sort_lines_by_position(self, lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Sort OCR lines by approximate reading order (top-to-bottom, left-to-right)."""
        if not lines:
            return []
        return sorted(lines, key=lambda item: (round(item["min_y"] / 10), item["min_x"]))

    def process_image(self, image_data: bytes, *, offline=False) -> Tuple[str, float, List[Dict[str, Any]]]:
        """Process image bytes and extract text.

        Args:
            image_data: Raw image bytes

        Returns:
            Tuple of (extracted_text, average_confidence, ocr_lines)
        """
        try:
            image = Image.open(BytesIO(image_data))
            image_array = np.array(image)

            # PaddleOCR v2.x uses ocr() method
            result = self._engine(offline).ocr(image_array, cls=True)
            if result and result[0]:
                result = result[0]

            text_lines, confidences, line_items = self._extract_text_from_result(result)
            line_items = self._sort_lines_by_position(line_items)
            combined_text = "\n".join([line["text"] for line in line_items] or text_lines)
            avg_confidence = sum(confidences) / len(confidences) if confidences else 0.0

            return combined_text, avg_confidence, line_items

        except Exception:
            logger.error("OCR processing failed")
            raise

    def _extract_pdf_text_layer(self, pdf_data: bytes) -> tuple[str, bool]:
        """Try to extract embedded text from PDF using invoice_core."""
        return extract_pdf_text_layer(pdf_data)

    def process_pdf(self, pdf_data: bytes, *, offline=False) -> Tuple[str, float, List[Dict[str, Any]]]:
        """Process PDF and extract text from all pages.

        First tries to extract embedded text layer (faster, more accurate for digital PDFs),
        then falls back to OCR for scanned PDFs.

        Args:
            pdf_data: Raw PDF bytes

        Returns:
            Tuple of (extracted_text, average_confidence, ocr_lines)
        """
        # First try to extract embedded text layer
        text_layer, has_useful_text = self._extract_pdf_text_layer(pdf_data)

        if has_useful_text:
            logger.info("Using PDF embedded text layer instead of OCR")
            # High confidence for embedded text
            return text_layer, 99.0, []

        # Fall back to OCR for scanned PDFs
        logger.info("PDF has no useful text layer, falling back to OCR")

        try:
            # Use higher DPI (300) for better text recognition
            # Some PDFs have text rendered as graphics which need higher resolution
            images = render_pdf_pages(pdf_data, dpi=300)
            logger.info(f"PDF converted to {len(images)} images at 300 DPI")

            all_text = []
            all_confidences = []
            all_lines: List[Dict[str, Any]] = []

            for image in images:
                image_array = np.array(image)

                # PaddleOCR v2.x uses ocr() method
                result = self._engine(offline).ocr(image_array, cls=True)
                if result and result[0]:
                    result = result[0]

                text_lines, confidences, line_items = self._extract_text_from_result(result)
                all_text.extend(text_lines)
                all_confidences.extend(confidences)
                all_lines.extend(line_items)

            all_lines = self._sort_lines_by_position(all_lines)
            combined_text = "\n".join([line["text"] for line in all_lines] or all_text)
            avg_confidence = sum(all_confidences) / len(all_confidences) if all_confidences else 0.0

            return combined_text, avg_confidence, all_lines

        except Exception:
            logger.error("PDF processing failed")
            raise


# Singleton instance
_ocr_service: Optional[OCRService] = None


def get_ocr_service() -> OCRService:
    """Get thread-safe OCRService singleton."""
    global _ocr_service
    if _ocr_service is None:
        with _ocr_lock:
            # Double-check after acquiring lock
            if _ocr_service is None:
                _ocr_service = OCRService()
    return _ocr_service


__all__ = [
    "OCRService",
    "FieldExtractor",
    "get_ocr_service",
    "get_field_extractor",
]
