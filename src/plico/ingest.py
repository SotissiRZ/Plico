from pathlib import Path
from types import SimpleNamespace

import psycopg

from plico.chunking import Chunk, chunk_pages
from plico.db import (
    all_chunks_for_reindex, check_index, file_sha256, replace_embeddings, store_document, touch_project,
)
from plico.embeddings import Embedder
from plico.errors import InvalidDocument
from plico.pdf import read_pdf


def embedding_text(filename: str, chunk: Chunk) -> str:
    context = f"Document : {filename}"
    if chunk.section:
        context += f"\nSection : {chunk.section}"
    return f"{context}\n\n{chunk.content}"


def ingest_pdf(
    connection: psycopg.Connection, path: str | Path, embedder: Embedder, project_id: int
) -> dict:
    path = Path(path)
    pages = read_pdf(path)
    chunks = chunk_pages(pages)
    unreadable = sum(page.unreadable for page in pages)
    if not chunks:
        if unreadable:
            raise InvalidDocument(
                "Ce PDF est scanné (pages en image) et l'OCR n'est pas installé : "
                "installe Tesseract avec la langue française pour pouvoir le lire."
            )
        raise InvalidDocument("Aucun texte lisible dans ce PDF.")
    # Le fichier est valide : on vérifie que le modèle d'embeddings est celui de l'index.
    check_index(connection, embedder.name, embedder.dimension)
    # Les embeddings sont calculés AVANT d'écrire en base : si Gemini échoue,
    # rien n'est enregistré et on peut simplement réessayer.
    embeddings = embedder.embed_documents([embedding_text(path.name, c) for c in chunks])
    document_id = store_document(
        connection, project_id, path.name, file_sha256(path), len(pages), chunks, embeddings
    )
    touch_project(connection, project_id)
    return {
        "document_id": document_id,
        "filename": path.name,
        "pages": len(pages),
        "ocr_pages": sum(page.ocr for page in pages),
        "unreadable_pages": unreadable,
        "chunks": len(chunks),
    }


def reindex(connection: psycopg.Connection, embedder: Embedder) -> int:
    """Recalcule tous les vecteurs avec le modèle d'embeddings configuré (après un changement).

    Tous les vecteurs sont calculés AVANT d'écrire : si le fournisseur échoue en route,
    l'ancien index reste intact.
    """
    rows = all_chunks_for_reindex(connection)
    texts = [embedding_text(filename, SimpleNamespace(section=section, content=content))
             for _id, filename, section, content in rows]
    vectors = embedder.embed_documents(texts) if texts else []
    replace_embeddings(connection, [row[0] for row in rows], vectors, embedder.name, embedder.dimension)
    return len(rows)
