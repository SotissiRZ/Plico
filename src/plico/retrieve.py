"""Recherche hybride : vecteurs + mots-clés, fusionnés par Reciprocal Rank Fusion."""
from dataclasses import dataclass

import psycopg
from pgvector import Vector

CANDIDATES = 30
RRF_K = 60

# Périmètre : un projet entier, ou un seul document. Appliqué aux deux recherches.
SCOPE = """
      (%(document_id)s::bigint IS NULL OR c.document_id = %(document_id)s)
      AND (%(project_id)s::bigint IS NULL
           OR c.document_id IN (SELECT id FROM documents WHERE project_id = %(project_id)s))"""

HYBRID_SQL = f"""
WITH vector_hits AS (
    SELECT c.id, row_number() OVER (ORDER BY c.embedding <=> %(embedding)s) AS rank
    FROM chunks c
    WHERE {SCOPE}
    ORDER BY c.embedding <=> %(embedding)s
    LIMIT %(candidates)s
),
keyword_query AS (
    SELECT replace(plainto_tsquery('french', %(query)s)::text, '&', '|')::tsquery AS q
),
keyword_hits AS (
    SELECT c.id,
           row_number() OVER (ORDER BY ts_rank_cd(c.search_vector, k.q) DESC, c.id) AS rank
    FROM chunks c, keyword_query k
    WHERE c.search_vector @@ k.q
      AND {SCOPE}
    ORDER BY rank
    LIMIT %(candidates)s
),
fused AS (
    SELECT COALESCE(v.id, k.id) AS id,
           COALESCE(1.0 / (%(rrf_k)s + v.rank), 0)
             + COALESCE(1.0 / (%(rrf_k)s + k.rank), 0) AS score
    FROM vector_hits v
    FULL OUTER JOIN keyword_hits k ON v.id = k.id
)
SELECT d.filename, c.page, c.section, c.content, f.score, c.document_id
FROM fused f
JOIN chunks c ON c.id = f.id
JOIN documents d ON d.id = c.document_id
ORDER BY f.score DESC, c.id
LIMIT %(limit)s
"""


@dataclass(frozen=True)
class SearchResult:
    filename: str
    page: int
    section: str | None
    content: str
    score: float
    document_id: int | None = None


def hybrid_search(
    connection: psycopg.Connection,
    query: str,
    query_embedding: list[float],
    limit: int = 5,
    document_id: int | None = None,
    project_id: int | None = None,
) -> list[SearchResult]:
    rows = connection.execute(
        HYBRID_SQL,
        {
            "embedding": Vector(query_embedding),
            "query": query,
            "document_id": document_id,
            "project_id": project_id,
            "candidates": CANDIDATES,
            "rrf_k": RRF_K,
            "limit": limit,
        },
    ).fetchall()
    return [SearchResult(*row[:4], float(row[4]), row[5]) for row in rows]


def project_passages(connection: psycopg.Connection, project_id: int) -> list[SearchResult]:
    """Tout le dossier d'un projet, document par document et page par page."""
    rows = connection.execute(
        """
        SELECT d.filename, c.page, c.section, c.content, 1.0::float8, c.document_id
        FROM chunks c JOIN documents d ON d.id = c.document_id
        WHERE d.project_id = %s
        ORDER BY d.filename, c.page, c.chunk_index
        """,
        (project_id,),
    ).fetchall()
    return [SearchResult(*row) for row in rows]


def page_passages(
    connection: psycopg.Connection, project_id: int, document_id: int, page: int
) -> list[SearchResult]:
    """Tous les morceaux d'une page d'un document du projet, dans l'ordre du texte."""
    rows = connection.execute(
        """
        SELECT d.filename, c.page, c.section, c.content, 1.0::float8, c.document_id
        FROM chunks c JOIN documents d ON d.id = c.document_id
        WHERE d.project_id = %s AND d.id = %s AND c.page = %s
        ORDER BY c.chunk_index
        """,
        (project_id, document_id, page),
    ).fetchall()
    return [SearchResult(*row) for row in rows]
