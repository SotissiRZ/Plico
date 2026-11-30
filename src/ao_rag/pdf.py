"""Lecture des PDF, page par page, avec OCR pour les pages scannées."""
from dataclasses import dataclass
from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image

# En dessous de ce nombre de caractères, on considère que la page est une image.
MIN_TEXT_CHARS = 40
OCR_DPI = 300
OCR_LANG = "fra"


@dataclass(frozen=True)
class Page:
    number: int  # commence à 1, comme dans un lecteur PDF
    text: str
    ocr: bool


def _ocr_page(page: pymupdf.Page) -> str:
    pix = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csGRAY)
    image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    return pytesseract.image_to_string(image, lang=OCR_LANG)


def read_pdf(path: str | Path) -> list[Page]:
    pages: list[Page] = []
    with pymupdf.open(path) as document:
        for index, page in enumerate(document, start=1):
            text = page.get_text("text").strip()
            used_ocr = len(text) < MIN_TEXT_CHARS
            if used_ocr:
                text = _ocr_page(page).strip()
            pages.append(Page(number=index, text=text, ocr=used_ocr))
    return pages
