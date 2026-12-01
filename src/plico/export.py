"""Export d'un document rédigé au format Word (.docx), prêt à compléter et à envoyer.

Les citations [n] servent à relire le brouillon dans Plico ; elles sont retirées du fichier.
Les « [à compléter : …] » restent, surlignés en jaune, pour ne pas en oublier un.
"""
import io
import re
import unicodedata

from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from docx.shared import Pt

from plico.actions import PLACEHOLDER_RE, clean_text

# Une ligne courte numérotée (« 1. Présentation », « 2.3 Moyens humains ») est un titre.
HEADING_RE = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S.{0,90}$")


def _add_runs(paragraph, text: str) -> None:
    """Texte du paragraphe, les champs à compléter surlignés."""
    position = 0
    for match in PLACEHOLDER_RE.finditer(text):
        if match.start() > position:
            paragraph.add_run(text[position:match.start()])
        run = paragraph.add_run(match.group(0))
        run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        position = match.end()
    if position < len(text):
        paragraph.add_run(text[position:])


def draft_to_docx(title: str, content: str) -> bytes:
    document = Document()
    document.styles["Normal"].font.name = "Calibri"
    document.styles["Normal"].font.size = Pt(11)
    document.add_heading(title, level=1)
    for line in clean_text(content).splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        if line.lstrip().startswith(("- ", "• ")):
            _add_runs(document.add_paragraph(style="List Bullet"), line.lstrip()[2:].strip())
        elif (match := HEADING_RE.match(line.strip())) and not line.rstrip().endswith((".", "?", "!", ";", ":")):
            level = min(match.group(1).count(".") + 2, 4)
            document.add_heading(line.strip(), level=level)
        else:
            _add_runs(document.add_paragraph(), line.strip())
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def filename_for(title: str) -> str:
    """« Demande d'éclaircissements » -> « demande-declaircissements.docx » (nom sans accents)."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower().replace("'", "")).strip("-")[:60]
    return f"{slug or 'document'}.docx"
