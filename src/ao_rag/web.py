"""Interface web locale : projets, documents, recherche et questions."""
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from google.genai import errors as genai_errors
from pydantic import BaseModel, Field

from ao_rag import db as store
from ao_rag.answer import GenerationUnavailable, Generator, GeminiGenerator, answer_question
from ao_rag.config import Settings, load_settings
from ao_rag.embeddings import Embedder, GeminiEmbedder
from ao_rag.ingest import ingest_pdf
from ao_rag.retrieve import hybrid_search

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PDF_DIR = Path("data/pdfs")
Role = Literal["soumissionnaire", "acheteur"]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: Role = "soumissionnaire"
    status: str | None = None
    reference: str | None = Field(default=None, max_length=200)
    organization: str | None = Field(default=None, max_length=300)
    deadline: datetime | None = None
    notes: str | None = Field(default=None, max_length=5000)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    role: Role | None = None
    status: str | None = None
    reference: str | None = Field(default=None, max_length=200)
    organization: str | None = Field(default=None, max_length=300)
    deadline: datetime | None = None
    notes: str | None = Field(default=None, max_length=5000)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=8, ge=1, le=30)
    document_id: int | None = None


def create_app(
    settings: Settings | None = None,
    embedder: Embedder | None = None,
    generator: Generator | None = None,
    pdf_dir: Path = DEFAULT_PDF_DIR,
) -> FastAPI:
    """Les paramètres permettent aux tests d'injecter de faux modèles et une autre base."""
    settings = settings or load_settings()
    pdf_dir.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="Assistant appels d'offres")
    models: dict[str, object] = {"embedder": embedder, "generator": generator}

    def db() -> Iterator[psycopg.Connection]:
        with store.connect(settings.database_url) as connection:
            yield connection

    def get_embedder() -> Embedder:
        # Créé à la première utilisation : l'interface s'ouvre même sans clé API.
        if models["embedder"] is None:
            try:
                models["embedder"] = GeminiEmbedder(
                    settings.gemini_api_key, settings.embedding_model, settings.embedding_dim
                )
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
        return models["embedder"]

    def get_generator() -> Generator:
        if models["generator"] is None:
            try:
                models["generator"] = GeminiGenerator(
                    settings.gemini_api_key, settings.generation_model, settings.fallback_model
                )
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
        return models["generator"]

    def project_or_404(project_id: int, connection=Depends(db)) -> dict:
        project = store.get_project(connection, project_id)
        if project is None:
            raise HTTPException(404, "Projet introuvable")
        return project

    def pdf_path(document: dict) -> Path:
        """Fichiers rangés par projet ; les PDF d'avant les projets sont restés à la racine."""
        path = pdf_dir / str(document["project_id"]) / document["filename"]
        legacy = pdf_dir / document["filename"]
        return path if path.is_file() or not legacy.is_file() else legacy

    def check_status(role: str, status: str | None) -> None:
        if status is not None and status not in store.STATUSES[role]:
            raise HTTPException(422, f"Statut « {status} » impossible pour le rôle « {role} »")

    @app.exception_handler(genai_errors.APIError)
    def gemini_error(_request, error: genai_errors.APIError):
        return JSONResponse({"detail": f"Erreur Gemini ({error.code}) : {error.message}"}, 502)

    @app.exception_handler(GenerationUnavailable)
    def generation_unavailable(_request, error: GenerationUnavailable):
        return JSONResponse({"detail": str(error)}, 503)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/meta")
    def meta() -> dict:
        return {"roles": store.ROLES, "statuses": store.STATUSES}

    # --- Projets -----------------------------------------------------------------

    @app.get("/api/projects")
    def projects(connection=Depends(db)) -> list[dict]:
        return store.list_projects(connection)

    @app.post("/api/projects", status_code=201)
    def create(body: ProjectCreate, connection=Depends(db)) -> dict:
        check_status(body.role, body.status)
        return store.create_project(connection, **body.model_dump(exclude_none=True))

    @app.get("/api/projects/{project_id}")
    def project(project=Depends(project_or_404)) -> dict:
        return project

    @app.patch("/api/projects/{project_id}")
    def update(body: ProjectUpdate, project=Depends(project_or_404), connection=Depends(db)):
        # null explicite = effacer le champ, sauf pour ceux qui sont obligatoires.
        fields = {
            key: value for key, value in body.model_dump(exclude_unset=True).items()
            if value is not None or key not in ("name", "role", "status")
        }
        role = fields.get("role") or project["role"]
        if "role" in fields and "status" not in fields and project["status"] not in store.STATUSES[role]:
            fields["status"] = store.STATUSES[role][0]  # changer de rôle remet le statut à zéro
        check_status(role, fields.get("status"))
        return store.update_project(connection, project["id"], **fields)

    @app.delete("/api/projects/{project_id}")
    def remove_project(project=Depends(project_or_404), connection=Depends(db)) -> dict:
        for document in store.list_documents(connection, project["id"]):
            pdf_path({**document, "project_id": project["id"]}).unlink(missing_ok=True)
        store.delete_project(connection, project["id"])
        shutil.rmtree(pdf_dir / str(project["id"]), ignore_errors=True)
        return {"deleted": project["id"]}

    # --- Documents ---------------------------------------------------------------

    @app.get("/api/projects/{project_id}/documents")
    def documents(project=Depends(project_or_404), connection=Depends(db)) -> list[dict]:
        return store.list_documents(connection, project["id"])

    @app.post("/api/projects/{project_id}/documents")
    def upload(
        file: UploadFile,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(get_embedder),
    ) -> dict:
        filename = Path(file.filename or "").name  # retire tout chemin envoyé par le navigateur
        if not filename.lower().endswith(".pdf"):
            raise HTTPException(400, "Seuls les fichiers PDF sont acceptés")
        target_dir = pdf_dir / str(project["id"])
        target_dir.mkdir(parents=True, exist_ok=True)
        # Écriture dans un fichier temporaire : un PDF illisible ne remplace pas un PDF existant.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / filename
            with tmp_path.open("wb") as out:
                shutil.copyfileobj(file.file, out)
            if tmp_path.stat().st_size == 0:
                raise HTTPException(400, "Le fichier est vide (0 octet) : retélécharge-le.")
            try:
                result = ingest_pdf(connection, tmp_path, embedder, project["id"])
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            except RuntimeError as error:  # PDF corrompu (PyMuPDF)
                raise HTTPException(422, f"PDF illisible : {error}") from error
            shutil.move(tmp_path, target_dir / filename)
        return result

    @app.delete("/api/documents/{document_id}")
    def remove_document(document_id: int, connection=Depends(db)) -> dict:
        document = store.get_document(connection, document_id)
        if document is None or not store.delete_document(connection, document_id):
            raise HTTPException(404, "Document introuvable")
        pdf_path(document).unlink(missing_ok=True)
        return {"deleted": document_id}

    @app.get("/api/documents/{document_id}/file")
    def pdf_file(document_id: int, connection=Depends(db)) -> FileResponse:
        document = store.get_document(connection, document_id)
        if document is None or not pdf_path(document).is_file():
            raise HTTPException(404, "Fichier PDF introuvable")
        return FileResponse(
            pdf_path(document), media_type="application/pdf", content_disposition_type="inline"
        )

    # --- Recherche et questions, toujours dans un projet -------------------------

    @app.post("/api/projects/{project_id}/search")
    def search(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(get_embedder),
    ):
        results = hybrid_search(
            connection, request.query, embedder.embed_query(request.query),
            request.k, request.document_id, project["id"],
        )
        return {"sources": [asdict(r) for r in results]}

    @app.post("/api/projects/{project_id}/ask")
    def ask(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(get_embedder),
        generator=Depends(get_generator),
    ):
        answer = answer_question(
            connection, request.query, embedder, generator,
            request.k, request.document_id, project["id"],
        )
        return {
            "answer": answer.text,
            "cited": answer.cited,
            "checks": [asdict(c) for c in answer.checks],
            "sources": [asdict(s) for s in answer.sources],
        }

    return app
