"""Découpage du texte. Un morceau reste sur une seule page pour citer la bonne page."""
import re
from dataclasses import dataclass

from ao_rag.pdf import Page

MAX_CHARS = 1200
OVERLAP_CHARS = 150
SECTION_RE = re.compile(r"^\s*(article\s+\d+[^\n]{0,100}|chapitre\s+[\divxlc]+[^\n]{0,100})", re.I)


@dataclass(frozen=True)
class Chunk:
    page: int
    section: str | None
    index: int
    content: str


def _hard_split(text: str) -> list[str]:
    """Coupe un bloc trop long sur les espaces, avec recouvrement."""
    parts: list[str] = []
    start = 0
    while len(text) - start > MAX_CHARS:
        end = text.rfind(" ", start + MAX_CHARS // 2, start + MAX_CHARS)
        if end == -1:
            end = start + MAX_CHARS
        parts.append(text[start:end].strip())
        start = max(start + 1, end - OVERLAP_CHARS)
    parts.append(text[start:].strip())
    return parts


def _blocks(text: str) -> list[str]:
    """Sépare en paragraphes et isole chaque titre d'article, même sans ligne vide."""
    lines: list[str] = []
    for line in text.splitlines():
        if SECTION_RE.match(line):
            lines.extend(["", line.strip(), ""])
        else:
            lines.append(line.strip())
    blocks = re.split(r"\n\s*\n", "\n".join(lines))
    return [" ".join(block.split()) for block in blocks if block.strip()]


def chunk_pages(pages: list[Page]) -> list[Chunk]:
    chunks: list[Chunk] = []
    section: str | None = None

    def emit(page: int, chunk_section: str | None, text: str) -> None:
        chunks.append(Chunk(page, chunk_section, len(chunks), text))

    for page in pages:
        buffer = ""
        buffer_section = section
        for block in _blocks(page.text):
            match = SECTION_RE.match(block)
            if match:
                if buffer:
                    emit(page.number, buffer_section, buffer)
                    buffer = ""
                section = match.group(1).strip()
                buffer_section = section
            for part in _hard_split(block):
                if buffer and len(buffer) + len(part) + 1 > MAX_CHARS:
                    emit(page.number, buffer_section, buffer)
                    buffer = ""
                    buffer_section = section
                buffer = f"{buffer} {part}".strip()
        if buffer:
            emit(page.number, buffer_section, buffer)
    return chunks
