"""Interface web locale : projets, documents, recherche, questions, agent et suivi."""
import json
import logging
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from plico import actions
from plico import db as store
from plico.agent import ProjectToolbox, run_agent, system_instruction
from plico.answer import Generator
from plico.conversation import answer_in_conversation, history_from_messages
from plico.config import Settings, load_settings
from plico.embeddings import Embedder
from plico.errors import AppError, explain
from plico.export import draft_to_docx, filename_for
from plico.fiche import LABELS, build_fiche
from plico.ingest import ingest_pdf
from plico.retrieve import hybrid_search
from plico.providers import make_embedder, make_generator
from plico.providers.base import ProviderError

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PDF_DIR = Path("data/pdfs")
MAX_UPLOAD_MB = 50
Role = Literal["soumissionnaire", "acheteur"]
MarketType = Literal["public", "prive"]

# Libellés des champs et traduction des erreurs de validation de Pydantic (en anglais).
FIELD_LABELS = {
    "name": "Nom", "role": "Rôle", "status": "Statut", "reference": "Référence",
    "organization": "Maître d'ouvrage", "deadline": "Date limite", "notes": "Notes",
    "market_type": "Type de marché",
    "query": "Question", "k": "Nombre de passages", "document_id": "Document", "file": "Fichier",
    "kind": "Type", "label": "Intitulé", "due_at": "Échéance", "done": "Fait", "items": "Éléments",
    "title": "Titre", "content": "Texte", "decision": "Décision", "signatory": "Signataire",
    "description": "Présentation",
}


def _validation_message(error: dict) -> str:
    field = FIELD_LABELS.get(str(error["loc"][-1]), str(error["loc"][-1]))
    context = error.get("ctx") or {}
    kind = error["type"]
    if kind == "missing":
        return f"{field} : champ obligatoire"
    if kind == "string_too_short":
        return f"{field} : ne peut pas être vide"
    if kind == "string_too_long":
        return f"{field} : trop long ({context.get('max_length')} caractères maximum)"
    if kind.startswith(("datetime", "date")):
        return f"{field} : date invalide"
    if kind in ("int_parsing", "int_type"):
        return f"{field} : nombre entier attendu"
    if kind in ("greater_than_equal", "less_than_equal"):
        return f"{field} : valeur hors limites"
    if kind == "literal_error":
        return f"{field} : valeur non autorisée"
    return f"{field} : valeur invalide"


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: Role = "soumissionnaire"
    status: str | None = None
    market_type: MarketType | None = None
    reference: str | None = Field(default=None, max_length=200)
    organization: str | None = Field(default=None, max_length=300)
    deadline: datetime | None = None
    notes: str | None = Field(default=None, max_length=5000)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    role: Role | None = None
    status: str | None = None
    market_type: MarketType | None = None
    reference: str | None = Field(default=None, max_length=200)
    organization: str | None = Field(default=None, max_length=300)
    deadline: datetime | None = None
    notes: str | None = Field(default=None, max_length=5000)


TaskKind = Literal["piece", "echeance", "tache"]


class TaskCreate(BaseModel):
    kind: TaskKind = "tache"
    label: str = Field(min_length=1, max_length=actions.MAX_LABEL_CHARS)
    due_at: datetime | None = None


class TaskUpdate(BaseModel):
    kind: TaskKind | None = None
    label: str | None = Field(default=None, min_length=1, max_length=actions.MAX_LABEL_CHARS)
    due_at: datetime | None = None
    done: bool | None = None


class AcceptRequest(BaseModel):
    items: list[int] | None = None  # tâches : positions des éléments retenus ; absent : tous
    title: str | None = Field(default=None, max_length=actions.MAX_TITLE_CHARS)  # document relu
    content: str | None = Field(default=None, max_length=actions.MAX_DOCUMENT_CHARS)
    decision: Literal["go", "no_go"] | None = None  # go / no-go : le choix de l'utilisateur
    note: str | None = Field(default=None, max_length=1000)


class DraftUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=actions.MAX_TITLE_CHARS)
    content: str | None = Field(default=None, min_length=1, max_length=actions.MAX_DOCUMENT_CHARS)


class Profile(BaseModel):
    name: str | None = Field(default=None, max_length=300)
    signatory: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=actions.MAX_PROFILE_CHARS)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=8, ge=1, le=30)
    document_id: int | None = None
    conversation_id: int | None = None  # absent : une nouvelle conversation est créée


def _unexpected(error: Exception) -> str:
    """Un bug : le détail technique va dans le journal, l'utilisateur reçoit une référence
    pour le retrouver, jamais une trace interne (chemins, SQL…)."""
    reference = uuid.uuid4().hex[:8]
    log.error("Erreur inattendue [%s]", reference, exc_info=error)
    return (f"Erreur inattendue du serveur (référence {reference}). "
            "Réessaie ; si elle persiste, le détail est dans le journal du serveur.")


def _ndjson(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False, default=str) + "\n"


def create_app(
    settings: Settings | None = None,
    embedder: Embedder | None = None,
    generator: Generator | None = None,
    pdf_dir: Path = DEFAULT_PDF_DIR,
) -> FastAPI:
    """Les paramètres permettent aux tests d'injecter de faux modèles et une autre base."""
    settings = settings or load_settings()
    pdf_dir.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="Plico")
    models: dict[str, object] = {"embedder": embedder, "generator": generator}

    def db() -> Iterator[psycopg.Connection]:
        with store.connect(settings.database_url) as connection:
            yield connection

    def get_embedder() -> Embedder:
        # Créé à la première utilisation : l'interface s'ouvre même sans clé API.
        if models["embedder"] is None:
            try:
                models["embedder"] = make_embedder(settings)
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
        return models["embedder"]

    def get_generator() -> Generator:
        if models["generator"] is None:
            try:
                models["generator"] = make_generator(settings)
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
        return models["generator"]

    def checked_embedder(connection=Depends(db), embedder=Depends(get_embedder)) -> Embedder:
        """L'embedder, s'il est bien celui qui a indexé la base (sinon : erreur 409 claire)."""
        store.check_index(connection, embedder.name, embedder.dimension)
        return embedder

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

    # --- Erreurs : toujours une réponse JSON {"detail": message lisible} -----------

    def known_error(_request: Request, error: Exception) -> JSONResponse:
        app_error = explain(error)
        log.warning("%s : %s", type(error).__name__, error)
        return JSONResponse({"detail": str(app_error)}, app_error.status)

    # Erreurs prévues : métier, base de données arrêtée, fournisseur d'IA (quota, clé, panne…).
    for error_class in (AppError, psycopg.OperationalError, ProviderError):
        app.add_exception_handler(error_class, known_error)

    @app.exception_handler(RequestValidationError)
    def invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
        messages = [_validation_message(e) for e in error.errors()]
        return JSONResponse({"detail": " ; ".join(messages), "errors": messages}, 422)

    @app.exception_handler(Exception)
    def unexpected_error(_request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": _unexpected(error)}, 500)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/meta")
    def meta() -> dict:
        return {"roles": store.ROLES, "statuses": store.STATUSES, "market_types": store.MARKET_TYPES,
                "task_kinds": actions.KINDS, "document_types": actions.DOCUMENT_TYPES,
                "evaluations": actions.EVALUATIONS, "recommendations": actions.RECOMMENDATIONS,
                "max_upload_mb": MAX_UPLOAD_MB}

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
        # Les erreurs (fichier vide, corrompu, Gemini…) remontent aux gestionnaires ci-dessus.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / filename
            limit = MAX_UPLOAD_MB * 1024 * 1024
            with tmp_path.open("wb") as out:
                while block := file.file.read(1024 * 1024):
                    if out.tell() + len(block) > limit:
                        raise HTTPException(413, f"Fichier trop volumineux ({MAX_UPLOAD_MB} Mo maximum)")
                    out.write(block)
            result = ingest_pdf(connection, tmp_path, embedder, project["id"])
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

    def conversation_messages(project: dict, conversation_id: int | None, connection) -> list[dict]:
        """Messages d'une conversation de CE projet (404 sinon : cloisonnement)."""
        if conversation_id is None:
            return []
        conversation = store.get_conversation(connection, conversation_id)
        if conversation is None or conversation["project_id"] != project["id"]:
            raise HTTPException(404, "Conversation introuvable")
        return store.list_messages(connection, conversation_id)

    def reply(project: dict, request: SearchRequest, payload: dict, answer_text: str, connection):
        conversation_id = store.save_exchange(
            connection, project["id"], request.conversation_id, request.query, answer_text, payload
        )
        return {"conversation_id": conversation_id, **payload}

    @app.post("/api/projects/{project_id}/search")
    def search(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(checked_embedder),
    ):
        # Recherche brute, sans IA : chaque question est prise telle quelle.
        conversation_messages(project, request.conversation_id, connection)
        results = hybrid_search(
            connection, request.query, embedder.embed_query(request.query),
            request.k, request.document_id, project["id"],
        )
        payload = {"mode": "search", "sources": [asdict(r) for r in results]}
        return reply(project, request, payload, "", connection)

    @app.post("/api/projects/{project_id}/ask")
    def ask(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(checked_embedder),
        generator=Depends(get_generator),
    ):
        messages = conversation_messages(project, request.conversation_id, connection)
        standalone, answer = answer_in_conversation(
            connection, request.query, history_from_messages(messages), embedder, generator,
            request.k, request.document_id, project["id"],
        )
        payload = {
            "mode": "ask",
            "standalone": standalone,  # question telle que comprise (reformulée si besoin)
            "answer": answer.text,
            "cited": answer.cited,
            "checks": [asdict(c) for c in answer.checks],
            "sources": [asdict(s) for s in answer.sources],
        }
        return reply(project, request, payload, answer.text, connection)

    @app.post("/api/projects/{project_id}/agent")
    def agent(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(checked_embedder),
        generator=Depends(get_generator),
    ) -> StreamingResponse:
        """L'agent mène sa recherche ; chaque étape est envoyée dès qu'elle commence et finit.

        Réponse en flux (une ligne JSON par événement : step, note, puis answer ou error) :
        l'écran montre ce que fait l'agent au lieu d'une attente muette de 10 à 30 s.
        """
        history = history_from_messages(conversation_messages(project, request.conversation_id, connection))

        def events() -> Iterator[str]:
            # Le flux part après la fin de la requête : il a sa propre connexion à la base.
            try:
                with store.connect(settings.database_url) as stream_connection:
                    toolbox = ProjectToolbox(stream_connection, project["id"], embedder,
                                             request.document_id, min(request.k, 12))
                    system = system_instruction(project, toolbox.documents, profile=toolbox.profile)
                    for event in run_agent(request.query, history, generator, toolbox, system):
                        if event["type"] == "answer":
                            payload = {key: value for key, value in event.items() if key != "type"}
                            # Enregistrée seulement une fois la réponse obtenue, comme pour /ask.
                            conversation_id = store.save_exchange(
                                stream_connection, project["id"], request.conversation_id,
                                request.query, payload["answer"], payload)
                            actions.link_conversation(stream_connection,
                                                      [p["id"] for p in payload["proposals"]], conversation_id)
                            event = {"type": "answer", "conversation_id": conversation_id, **payload}
                        yield _ndjson(event)
            except Exception as error:  # le statut HTTP est déjà parti : l'erreur devient un événement
                app_error = explain(error)
                if app_error is not None:
                    log.warning("%s : %s", type(error).__name__, error)
                yield _ndjson({"type": "error", "detail": str(app_error) if app_error else _unexpected(error)})

        return StreamingResponse(events(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # --- Actions : propositions de l'agent et suivi du projet -----------------------
    # L'agent ne fait que proposer ; ces routes, appelées par un clic de l'utilisateur,
    # sont les seules à créer ou modifier des tâches.

    def proposal_or_404(proposal_id: int, connection=Depends(db)) -> dict:
        proposal = actions.get_proposal(connection, proposal_id)
        if proposal is None:
            raise HTTPException(404, "Proposition introuvable")
        return proposal

    def task_or_404(task_id: int, connection=Depends(db)) -> dict:
        task = actions.get_task(connection, task_id)
        if task is None:
            raise HTTPException(404, "Tâche introuvable")
        return task

    @app.get("/api/projects/{project_id}/proposals")
    def proposals(project=Depends(project_or_404), connection=Depends(db)) -> list[dict]:
        return actions.list_proposals(connection, project["id"])

    @app.post("/api/proposals/{proposal_id}/accept")
    def accept(body: AcceptRequest, proposal=Depends(proposal_or_404), connection=Depends(db)) -> dict:
        return actions.decide_proposal(connection, proposal["id"], True, body.items, body.title,
                                       body.content, body.decision, body.note)

    @app.post("/api/proposals/{proposal_id}/reject")
    def reject(proposal=Depends(proposal_or_404), connection=Depends(db)) -> dict:
        return actions.decide_proposal(connection, proposal["id"], False)

    @app.get("/api/projects/{project_id}/tasks")
    def tasks(project=Depends(project_or_404), connection=Depends(db)) -> list[dict]:
        return actions.list_tasks(connection, project["id"])

    @app.post("/api/projects/{project_id}/tasks", status_code=201)
    def add_task(body: TaskCreate, project=Depends(project_or_404), connection=Depends(db)) -> dict:
        if body.kind == "echeance" and body.due_at is None:
            raise HTTPException(422, "Une échéance doit avoir une date")
        return actions.create_task(connection, project["id"], body.kind, body.label.strip(), body.due_at)

    @app.patch("/api/tasks/{task_id}")
    def edit_task(body: TaskUpdate, task=Depends(task_or_404), connection=Depends(db)) -> dict:
        fields = body.model_dump(exclude_unset=True)
        fields = {k: v for k, v in fields.items() if v is not None or k == "due_at"}
        if (fields.get("kind", task["kind"]) == "echeance"
                and (fields["due_at"] if "due_at" in fields else task["due_at"]) is None):
            raise HTTPException(422, "Une échéance doit avoir une date")
        return actions.update_task(connection, task["id"], **fields)

    @app.delete("/api/tasks/{task_id}")
    def remove_task(task=Depends(task_or_404), connection=Depends(db)) -> dict:
        actions.delete_task(connection, task["id"])
        return {"deleted": task["id"]}

    def draft_or_404(draft_id: int, connection=Depends(db)) -> dict:
        draft = actions.get_draft(connection, draft_id)
        if draft is None:
            raise HTTPException(404, "Document introuvable")
        return draft

    @app.get("/api/projects/{project_id}/drafts")
    def drafts(project=Depends(project_or_404), connection=Depends(db)) -> list[dict]:
        return actions.list_drafts(connection, project["id"])

    @app.get("/api/projects/{project_id}/decision")
    def decision(project=Depends(project_or_404), connection=Depends(db)) -> dict | None:
        return actions.latest_decision(connection, project["id"])

    @app.patch("/api/drafts/{draft_id}")
    def edit_draft(body: DraftUpdate, draft=Depends(draft_or_404), connection=Depends(db)) -> dict:
        return actions.update_draft(connection, draft["id"], body.title, body.content)

    @app.delete("/api/drafts/{draft_id}")
    def remove_draft(draft=Depends(draft_or_404), connection=Depends(db)) -> dict:
        actions.delete_draft(connection, draft["id"])
        return {"deleted": draft["id"]}

    @app.get("/api/drafts/{draft_id}/docx")
    def draft_docx(draft=Depends(draft_or_404)) -> Response:
        """Le document au format Word, sans les citations [n], champs à compléter surlignés."""
        return Response(
            draft_to_docx(draft["title"], draft["content"]),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{filename_for(draft["title"])}"'})

    @app.get("/api/profile")
    def profile(connection=Depends(db)) -> dict:
        return actions.get_profile(connection)

    @app.put("/api/profile")
    def save_profile(body: Profile, connection=Depends(db)) -> dict:
        return actions.save_profile(connection, **{k: (v or "").strip() for k, v in body.model_dump().items()})

    @app.get("/api/upcoming")
    def upcoming(days: int = 30, connection=Depends(db)) -> list[dict]:
        """Rappels : échéances en retard ou à venir, tous projets confondus."""
        return actions.upcoming(connection, max(1, min(days, 365)))

    # --- Fiche de synthèse ---------------------------------------------------------

    @app.get("/api/projects/{project_id}/fiche")
    def fiche(project=Depends(project_or_404), connection=Depends(db)) -> dict:
        return {"fiche": store.get_fiche(connection, project["id"]), "labels": LABELS}

    @app.post("/api/projects/{project_id}/fiche")
    def generate_fiche(
        project=Depends(project_or_404),
        connection=Depends(db),
        embedder=Depends(checked_embedder),
        generator=Depends(get_generator),
    ) -> dict:
        # Synchrone (10 à 30 s) : un traitement en arrière-plan viendra avec la mise en ligne.
        built = build_fiche(connection, project["id"], embedder, generator)
        return {"fiche": store.save_fiche(connection, project["id"], built), "labels": LABELS}

    # --- Conversations -----------------------------------------------------------

    @app.get("/api/projects/{project_id}/conversations")
    def conversations(project=Depends(project_or_404), connection=Depends(db)) -> list[dict]:
        return store.list_conversations(connection, project["id"])

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: int, connection=Depends(db)) -> dict:
        found = store.get_conversation(connection, conversation_id)
        if found is None:
            raise HTTPException(404, "Conversation introuvable")
        return {**found, "messages": store.list_messages(connection, conversation_id)}

    @app.delete("/api/conversations/{conversation_id}")
    def remove_conversation(conversation_id: int, connection=Depends(db)) -> dict:
        if not store.delete_conversation(connection, conversation_id):
            raise HTTPException(404, "Conversation introuvable")
        return {"deleted": conversation_id}

    return app
