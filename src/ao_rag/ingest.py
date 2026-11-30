from pathlib import Path

import psycopg

from ao_rag.chunking import Chunk, chunk_pages
from ao_rag.db import file_sha256, store_document, touch_project
from ao_rag.embeddings import Embedder
from ao_rag.pdf import read_pdf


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
    if not chunks:
        raise ValueError(f"Aucun texte lisible dans {path.name}")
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
        "chunks": len(chunks),
    }
