"""Lecture des PDF, page par page, avec OCR pour les pages scannées."""
import logging
from dataclasses import dataclass
from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image

from plico.errors import InvalidDocument

log = logging.getLogger(__name__)

# En dessous de ce nombre de caractères, on considère que la page est une image.
MIN_TEXT_CHARS = 40
OCR_DPI = 300
OCR_LANG = "fra"


@dataclass(frozen=True)
class Page:
    number: int  # commence à 1, comme dans un lecteur PDF
    text: str
    ocr: bool
    unreadable: bool = False  # page scannée qu'on n'a pas pu lire (OCR indisponible)


def _ocr_page(page: pymupdf.Page) -> str:
    pix = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csGRAY)
    image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    return pytesseract.image_to_string(image, lang=OCR_LANG)


def _open(source: Path | bytes) -> pymupdf.Document:
    """Un PDF, depuis un fichier ou depuis son contenu (fichier envoyé, pas encore rangé)."""
    name = source.name if isinstance(source, Path) else "fichier envoyé"
    if isinstance(source, Path):
        if not source.is_file():
            raise InvalidDocument(f"Fichier introuvable : {source.name}")
        # Ouvert depuis la mémoire : sous Windows, un échec d'ouverture laissait le fichier
        # verrouillé, ce qui empêchait ensuite de le supprimer.
        source = source.read_bytes()
    if not source:
        raise InvalidDocument("Le fichier est vide (0 octet) : retélécharge-le.")
    try:
        document = pymupdf.open(stream=source, filetype="pdf")
    except (pymupdf.FileDataError, RuntimeError) as error:
        log.info("PDF illisible %s : %s", name, error)
        raise InvalidDocument(
            "Ce fichier n'est pas un PDF valide ou il est endommagé."
        ) from error
    if document.needs_pass:
        document.close()
        raise InvalidDocument(
            "Ce PDF est protégé par un mot de passe : enregistrez une copie sans mot de passe "
            "puis réessayez."
        )
    return document


def page_count(source: str | Path | bytes) -> int:
    """Nombre de pages, en vérifiant que le PDF s'ouvre (vide, abîmé, protégé : erreur claire).
    Rapide : sert à refuser un mauvais fichier tout de suite, avant de le mettre en file."""
    with _open(source if isinstance(source, bytes) else Path(source)) as document:
        return document.page_count


def read_pdf(path: str | Path) -> list[Page]:
    pages: list[Page] = []
    ocr_available = True  # on n'essaie plus l'OCR après un premier échec
    with _open(Path(path)) as document:
        for index, page in enumerate(document, start=1):
            text = page.get_text("text").strip()
            used_ocr = unreadable = False
            if len(text) < MIN_TEXT_CHARS:
                if ocr_available:
                    try:
                        text = _ocr_page(page).strip()
                        used_ocr = True
                    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError) as error:
                        # Sans OCR, on garde les pages lisibles au lieu de tout refuser.
                        log.warning("OCR indisponible, pages scannées ignorées : %s", error)
                        ocr_available = False
                unreadable = not used_ocr
            pages.append(Page(number=index, text=text, ocr=used_ocr, unreadable=unreadable))
    return pages
