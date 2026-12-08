"""Interface web : comptes, projets, documents, recherche, questions, agent et suivi."""
import json
import os
import re
import logging
import mimetypes
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Literal

import anyio
import anyio.to_thread
import psycopg
from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from plico import access, accounts, actions, alerts, dossier, jobs, monitoring, twofactor, veille
from plico import db as store
from plico.agent import ProjectToolbox, run_agent, system_instruction
from plico.answer import Generator
from plico.conversation import answer_in_conversation, history_from_messages
from plico.config import Settings, load_settings
from plico.embeddings import Embedder
from plico.errors import AppError, explain
from plico.export import draft_to_docx, filename_for
from plico.fiche import LABELS
from plico.keys import ALLOWED_PROVIDERS, GeneratorResolver, clear_key, key_info, save_key
from plico.mail import send_mail
from plico.pdf import page_count
from plico.protect import TrustedProxy
from plico.retrieve import hybrid_search
from plico.storage import LocalStorage, Storage, make_storage
from plico.providers import make_embedder, make_generator
from plico.providers.base import ProviderError

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PDF_DIR = Path("data/pdfs")
MAX_UPLOAD_MB = 50
UPLOAD_LIMIT = (MAX_UPLOAD_MB + 5) * 1024 * 1024  # un fichier et l'enveloppe du formulaire
Role = Literal["soumissionnaire", "acheteur"]
MarketType = Literal["public", "prive"]
SMALL_BODY_LIMIT = 2 * 1024 * 1024  # requêtes ordinaires (JSON)
SESSION_COOKIE = "plico_session"

# Libellés des champs et traduction des erreurs de validation de Pydantic (en anglais).
FIELD_LABELS = {
    "name": "Nom", "role": "Rôle", "status": "Statut", "reference": "Référence",
    "organization": "Maître d'ouvrage", "deadline": "Date limite", "notes": "Notes",
    "market_type": "Type de marché",
    "query": "Question", "k": "Nombre de passages", "document_id": "Document", "file": "Fichier",
    "kind": "Type", "label": "Intitulé", "due_at": "Échéance", "done": "Fait", "items": "Éléments",
    "title": "Titre", "content": "Texte", "decision": "Décision", "signatory": "Signataire",
    "description": "Présentation", "email": "E-mail", "password": "Mot de passe",
    "invitation": "Code d'invitation", "current": "Mot de passe actuel", "new": "Nouveau mot de passe",
    "company": "Organisation", "profile": "Profil", "country": "Pays", "message": "Message",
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


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)
    code: str | None = Field(default=None, max_length=40)  # double authentification (ou code de secours)


class TwoFactorCode(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class TwoFactorDisable(BaseModel):
    password: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=40)


class SignupRequest(LoginRequest):
    invitation: str = Field(min_length=4, max_length=40)
    accept_terms: bool = False  # conditions d'utilisation et politique de confidentialité


class ForgotRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)


class ResetRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=1, max_length=200)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=200)
    new: str = Field(min_length=1, max_length=200)


class AccountDelete(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class AccessRequestCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=3, max_length=320)
    company: str = Field(default="", max_length=160)  # « organization » désigne déjà le maître d'ouvrage
    profile: Literal["entreprise", "acheteur", "autre"]
    country: str = Field(default="", max_length=80)
    message: str = Field(default="", max_length=2000)
    accept_privacy: bool = False
    website: str = Field(default="", max_length=200)  # champ piège, invisible : seul un robot le remplit


class InvitationCreate(BaseModel):
    note: str = Field(default="", max_length=200)
    days: int = Field(default=accounts.INVITATION_DAYS, ge=1, le=90)


class AiKey(BaseModel):
    provider: str = Field(min_length=2, max_length=40)
    model: str = Field(min_length=1, max_length=200)
    api_key: str = Field(min_length=8, max_length=500)


class PieceProvider(BaseModel):
    company_document_id: int | None = None
    draft_id: int | None = None


class PieceRequirement(BaseModel):
    required_count: int | None = Field(default=None, ge=1, le=20)  # null : lu dans l'intitulé
    validity_months: int | None = Field(default=None, ge=1, le=120)


class CompanyDocumentUpdate(BaseModel):
    kind: str | None = None
    label: str | None = Field(default=None, min_length=1, max_length=300)
    issued_on: date | None = None
    expires_on: date | None = None


class PastedAlert(BaseModel):
    text: str = Field(min_length=20, max_length=alerts.MAX_TEXT_CHARS)


class WatchSettings(BaseModel):
    enabled: bool
    email: bool = True  # e-mail du matin
    countries: list[str] = Field(default_factory=list, max_length=40)
    keywords: str | None = Field(default=None, max_length=1000)


class AccountSettings(BaseModel):
    email_reminders: bool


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
            "Réessayez ; si elle persiste, le détail est dans le journal du serveur.")


def jsonable(row: dict) -> dict:
    """Ligne de la base -> JSON (dates en texte), pour les réponses construites à la main."""
    return json.loads(json.dumps(row, default=str))


def _send_quietly(settings: Settings, to: str, subject: str, body: str) -> None:
    """Envoi après la réponse : un échec est consigné, sans rien révéler à l'utilisateur."""
    try:
        send_mail(settings, to, subject, body)
    except Exception:
        log.exception("E-mail non envoyé (%s)", subject)


def _ndjson(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False, default=str) + "\n"


AI_THREADS = 48  # conversations avec l'IA traitées en même temps par processus (les autres attendent)


def _route(request: Request) -> str:
    """Le modèle de la route (« /api/projects/{project_id} »), sinon « autre » (adresse inconnue)."""
    route = request.scope.get("route")
    return getattr(route, "path", "autre")


def create_app_from_env() -> FastAPI:
    """Point d'entrée de chaque processus quand le serveur en lance plusieurs (serve --workers N)."""
    # Chaque processus repart de zéro : journal et suivi des erreurs sont à configurer à nouveau.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s")
    monitoring.init_sentry(load_settings(), "web")
    return create_app(trust_proxy=os.environ.get("PLICO_TRUST_PROXY") == "1")


def create_app(
    settings: Settings | None = None,
    embedder: Embedder | None = None,
    generator: Generator | None = None,
    pdf_dir: Path = DEFAULT_PDF_DIR,
    inline_jobs: bool = False,
    storage: Storage | None = None,
    trust_proxy: bool = False,
) -> FastAPI:
    """Les paramètres permettent aux tests d'injecter de faux modèles et une autre base.

    pdf_dir : dossier des fichiers quand le stockage est local (PLICO_STORAGE=local, par défaut).
    inline_jobs : les tâches (import, fiche) sont exécutées dans la requête elle-même, au lieu
    d'attendre un worker (tests ; la réponse a la même forme)."""
    settings = settings or load_settings()
    if storage is None:
        try:
            storage = make_storage(settings, pdf_dir)
        except ValueError as error:  # configuration incomplète : refus de démarrer, message clair
            raise AppError(str(error)) from error
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        store.close_pools()  # arrêt du serveur : les connexions à la base sont rendues proprement

    app = FastAPI(title="Plico", lifespan=lifespan)
    # Taille des requêtes comptée pendant leur lecture (un envoi « par morceaux » n'annonce pas la sienne) :
    # 2 Mo pour chaque route, sauf l'envoi de fichiers (UPLOAD_LIMIT). Posée sur les routes et non sur
    # toute l'application, pour que la vérification de Plico (Content-Length, réponse en français) passe d'abord.
    app.router.max_body_size = SMALL_BODY_LIMIT
    models: dict[str, object] = {"embedder": embedder, "generator": generator}

    def db() -> Iterator[psycopg.Connection]:
        # Connexion prêtée par la réserve du processus, validée si tout s'est bien passé (annulée
        # sinon) et rendue dès la fin de la fonction de la route, AVANT l'envoi de la réponse :
        # une réponse en flux (l'agent) ne la garde donc pas pendant toute la conversation.
        with store.pooled(settings.database_url, settings.db_pool_size) as connection:
            yield connection

    # Au plus autant de requêtes dans `db` que de connexions dans la réserve : les suivantes attendent
    # leur tour SANS occuper de fil. Sinon, interblocage constaté au test de charge : les requêtes
    # qui attendent une connexion prennent les 40 fils du serveur, et celles qui en ont une n'ont plus
    # de fil pour s'exécuter ; tout se fige jusqu'au délai de 10 s (20 à 25 % d'échecs à 80 utilisateurs).
    DB = Depends(db, scope="function", max_concurrency=settings.db_pool_size)

    models_lock = threading.Lock()

    def get_embedder() -> Embedder:
        # Créé à la première utilisation : l'interface s'ouvre même sans clé API.
        with models_lock:  # deux premières requêtes simultanées : un seul embedder
            if models["embedder"] is None:
                try:
                    models["embedder"] = make_embedder(settings)
                except ValueError as error:
                    raise AppError(str(error), 400) from error
        return models["embedder"]

    def get_generator() -> Generator:
        """Le modèle de Plico (sa clé, ses quotas). Un seul par processus, créé sous verrou : deux
        chaînes auraient chacune leur file d'attente, et la limite d'appels simultanés doublerait."""
        with models_lock:
            if models["generator"] is None:
                try:
                    models["generator"] = make_generator(settings)
                except ValueError as error:
                    raise AppError(str(error), 400) from error
        return models["generator"]

    def borrow():
        """Connexion empruntée le temps d'une lecture ou d'une écriture (voir store.borrower)."""
        return store.pooled(settings.database_url, settings.db_pool_size)

    # Fils réservés aux traitements qui attendent l'IA (agent, question). Le code synchrone de
    # FastAPI tourne dans un réservoir de 40 fils par processus : une conversation en occupait un
    # pendant toute la réflexion du modèle, et quelques dizaines suffisaient à priver les autres
    # pages de fils ; elles attendaient alors en gardant leur connexion, jusqu'à vider la réserve
    # (constaté au test de charge : 15 % d'échecs à 80 utilisateurs). Avec leurs propres fils, les
    # conversations en trop attendent leur tour sans rien bloquer d'autre.
    ai_threads = anyio.CapacityLimiter(AI_THREADS)

    async def in_ai_threads(iterator: Iterator[str]):
        """Flux d'un générateur synchrone, dont chaque étape tourne dans les fils réservés à l'IA."""
        while (chunk := await anyio.to_thread.run_sync(next, iterator, None, limiter=ai_threads)) is not None:
            yield chunk

    # Le modèle d'un compte : sa clé personnelle s'il en a une, sinon celui de Plico.
    generators = GeneratorResolver(settings, get_generator)
    worker = jobs.Worker(settings, storage, get_embedder, generators)
    app.state.worker = worker  # pour « plico serve », qui le fait tourner dans un fil à part

    def checked_embedder(connection=DB, embedder=Depends(get_embedder)) -> Embedder:
        """L'embedder, s'il est bien celui qui a indexé la base (sinon : erreur 409 claire)."""
        store.check_index(connection, embedder.name, embedder.dimension)
        return embedder

    # --- Comptes : chaque requête est faite par un utilisateur, qui ne voit que ses données ---

    throttle = accounts.LoginThrottle()
    limits = settings.limits
    # Freins contre les robots : par adresse IP, sur les routes publiques sensibles, et en général.
    login_limit = accounts.SharedRateLimiter("connexion", 30, 900, "Trop de tentatives de connexion depuis cette adresse : réessayez dans 15 minutes.")
    signup_limit = accounts.SharedRateLimiter("inscription", 10, 3600, "Trop d'inscriptions depuis cette adresse : réessayez dans une heure.")
    forgot_limit = accounts.SharedRateLimiter("oubli", 5, 3600, "Trop de demandes depuis cette adresse : réessayez dans une heure.")
    reset_limit = accounts.SharedRateLimiter("reinitialisation", 10, 3600, "Trop d'essais depuis cette adresse : réessayez dans une heure.")
    request_limit = accounts.SharedRateLimiter("demande_acces", 5, 3600, "Trop de demandes depuis cette adresse : réessayez dans une heure.")
    email_enabled = bool(settings.brevo_api_key or settings.smtp_host)
    https_only = settings.secure_cookies or settings.public_url.startswith("https://")
    global_limit = accounts.RateLimiter(1500, 300, "Trop de requêtes : patientez quelques minutes.")

    def client_ip(request: Request) -> str | None:
        # Derrière Caddy (--proxy), uvicorn remplace l'adresse par celle du visiteur (X-Forwarded-For).
        return request.client.host if request.client else None

    def current_user(request: Request, connection=DB) -> dict:
        user = accounts.session_user(connection, request.cookies.get(SESSION_COOKIE))
        if user is None:
            raise accounts.AuthRequired("Connectez-vous pour continuer.")
        return user

    def admin_user(user=Depends(current_user)) -> dict:
        if not user["is_admin"]:
            raise HTTPException(403, "Réservé à l'administrateur")
        if settings.admin_2fa_required and not user["totp_enabled"]:
            # Un mot de passe volé ne doit pas ouvrir l'administration (tous les comptes, le journal).
            raise HTTPException(403, "L'administration exige la double authentification : activez-la dans "
                                     "« Mon compte », puis revenez ici.")
        return user

    def owned_project(connection, project_id: int, user: dict, missing: str = "Projet introuvable") -> dict:
        """Le projet, s'il appartient à l'utilisateur. Sinon 404, et non 403 : on ne révèle même
        pas qu'il existe. Toute donnée (document, conversation, tâche…) passe par ce contrôle."""
        project = store.get_project(connection, project_id)
        if project is None or project["owner_id"] != user["id"]:
            raise HTTPException(404, missing)
        return project

    def owned(item: dict | None, missing: str, connection, user: dict) -> dict:
        if item is None:
            raise HTTPException(404, missing)
        owned_project(connection, item["project_id"], user, missing)
        return item

    def project_or_404(project_id: int, connection=DB, user=Depends(current_user)) -> dict:
        return owned_project(connection, project_id, user)

    def with_session(body: dict, token: str, status: int = 200) -> JSONResponse:
        response = JSONResponse(body, status)
        # HttpOnly : illisible par le JavaScript ; SameSite=Lax : non envoyé par les formulaires
        # d'autres sites ; Secure (en ligne) : seulement en HTTPS.
        response.set_cookie(SESSION_COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True,
                            samesite="lax", secure=https_only, path="/")
        return response

    def pdf_key(document: dict) -> str:
        """Fichiers rangés par projet ; les PDF d'avant les projets sont restés à la racine."""
        key = f"{document['project_id']}/{document['filename']}"
        legacy = document["filename"]
        return key if storage.exists(key) or not storage.exists(legacy) else legacy

    def file_response(key: str, missing: str, filename: str | None = None, media_type: str | None = None,
                      inline: bool = False) -> Response:
        """Un fichier du stockage : depuis le disque, ou transmis par blocs depuis R2 (jamais tout en mémoire)."""
        disposition = "inline" if inline else "attachment"
        if isinstance(storage, LocalStorage):
            path = storage.path(key)
            if not path.is_file():
                raise HTTPException(404, missing)
            return FileResponse(path, media_type=media_type, filename=filename, content_disposition_type=disposition)
        size = storage.size(key)
        if size is None:
            raise HTTPException(404, missing)
        headers = {"Content-Length": str(size)}
        if filename:
            quoted = urllib.parse.quote(filename)
            headers["Content-Disposition"] = (f"{disposition}; filename*=utf-8''{quoted}" if quoted != filename
                                              else f'{disposition}; filename="{filename}"')
        media_type = media_type or mimetypes.guess_type(filename or key)[0] or "application/octet-stream"
        return StreamingResponse(storage.iter_bytes(key), media_type=media_type, headers=headers)

    def queue(connection, user: dict, project_id: int | None, kind: str, payload: dict) -> dict:
        """Met une tâche en file ; la page suit /api/jobs/{id}."""
        job = jobs.enqueue(connection, user["id"], project_id, kind, payload)
        if inline_jobs:
            worker.run_once(connection, job["id"])
        return jsonable(jobs.get_job(connection, job["id"]))

    def start(connection, user: dict, project_id: int | None, kind: str, payload: dict) -> JSONResponse:
        """Met une tâche en file et répond aussitôt (202)."""
        return JSONResponse(queue(connection, user, project_id, kind, payload), 202)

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

    GENERIC_HTTP = {400: "Requête invalide.", 401: "Connectez-vous pour continuer.", 403: "Accès refusé.",
                    404: "Introuvable.", 405: "Action non permise ici.", 413: "Requête trop volumineuse.",
                    429: "Trop de requêtes : patientez quelques minutes."}

    @app.exception_handler(StarletteHTTPException)
    def http_error(_request: Request, error: StarletteHTTPException) -> JSONResponse:
        # Nos messages sont déjà en français ; ceux du framework (« Not Found »…) sont traduits.
        framework = {"Not Found", "Method Not Allowed", "Unauthorized", "Forbidden", "Bad Request",
                     "Request Entity Too Large", "Content Too Large", "Too Many Requests", "Internal Server Error"}
        detail = error.detail if isinstance(error.detail, str) and error.detail and error.detail not in framework \
            else GENERIC_HTTP.get(error.status_code, "Erreur.")
        return JSONResponse({"detail": detail}, error.status_code, headers=getattr(error, "headers", None))

    @app.exception_handler(RequestValidationError)
    def invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
        messages = [_validation_message(e) for e in error.errors()]
        return JSONResponse({"detail": " ; ".join(messages), "errors": messages}, 422)

    @app.exception_handler(Exception)
    def unexpected_error(_request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": _unexpected(error)}, 500)

    UPLOAD_PATHS = ("/documents", "/company-documents", "/attachment", "/alerts/file")

    def body_limit(path: str) -> int:
        return UPLOAD_LIMIT if path.endswith(UPLOAD_PATHS) else SMALL_BODY_LIMIT
    UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

    @app.middleware("http")
    async def protections(request: Request, call_next):
        """Avant toute route : requêtes venues d'autres sites refusées, taille bornée, débit limité."""
        if request.method in UNSAFE_METHODS:
            # Un autre site ne peut pas faire agir le navigateur d'un utilisateur connecté (CSRF) :
            # l'origine déclarée par le navigateur doit être Plico lui-même (« null » : cadre isolé
            # ou redirection venue d'ailleurs, refusée aussi).
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            if request.headers.get("sec-fetch-site") == "cross-site" or (
                    origin and origin.split("://", 1)[-1] != host):
                return JSONResponse({"detail": "Requête refusée : elle ne vient pas de Plico."}, 403)
        size = request.headers.get("content-length")
        if size and size.isdigit() and int(size) > body_limit(request.url.path):  # refus immédiat ; sinon compté (BodySizeLimit)
            return JSONResponse({"detail": "Requête trop volumineuse."}, 413)
        if request.url.path.startswith("/api/"):
            try:
                global_limit.check(client_ip(request))
            except AppError as error:
                return JSONResponse({"detail": str(error)}, 429)
        return await call_next(request)

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        """Requêtes lentes ou en erreur : une ligne dans le journal, avec la route et non l'adresse
        exacte (qui peut contenir un code d'invitation ou un identifiant)."""
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            monitoring.log_request(request.method, _route(request), 500, time.perf_counter() - started)
            raise
        monitoring.log_request(request.method, _route(request), response.status_code, time.perf_counter() - started)
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")  # données privées : jamais en cache
        # Défenses du navigateur : pas d'affichage dans un cadre d'un autre site, pas de
        # devinette du type de fichier, pas d'adresse transmise ailleurs, scripts du site seulement.
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if https_only or request.url.scheme == "https":  # le navigateur n'utilisera plus que HTTPS
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        # Scripts : uniquement les fichiers du site (/assets/*.js), jamais de script écrit dans la page.
        # Un texte piégé (PDF, avis, e-mail, réponse de l'IA) qui passerait l'échappement ne
        # pourrait donc toujours pas s'exécuter.
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        return response

    @app.get("/healthz", include_in_schema=False)
    def healthz(connection=DB) -> dict:
        """Pour Docker et le proxy : le serveur répond et la base aussi."""
        connection.execute("SELECT 1")
        return {"ok": True}

    def page(name: str) -> FileResponse:
        """Page HTML : toujours revalidée, pour qu'une nouvelle version s'affiche sans vider le cache du navigateur."""
        return FileResponse(STATIC_DIR / name, headers={"Cache-Control": "no-cache"})

    @app.get("/legal/{name}", include_in_schema=False)
    def legal(name: str) -> FileResponse:
        pages = {"confidentialite": "legal-confidentialite.html", "conditions": "legal-conditions.html"}
        if name not in pages:
            raise HTTPException(404, "Page introuvable")
        return page(pages[name])

    @app.get("/", include_in_schema=False)
    def home() -> FileResponse:
        """Le site public, pour tous : un compte connecté y trouve « Ouvrir l'application » au lieu de « Se connecter »."""
        return page("landing.html")

    @app.get("/app", include_in_schema=False)
    def application() -> FileResponse:
        return page("index.html")

    ASSETS = {"logo.svg": "image/svg+xml", "favicon.svg": "image/svg+xml",
              "app.js": "text/javascript; charset=utf-8", "landing.js": "text/javascript; charset=utf-8"}

    @app.get("/assets/{name}", include_in_schema=False)
    def asset(name: str) -> FileResponse:
        if name not in ASSETS:
            raise HTTPException(404, "Introuvable")
        # Scripts : revalidés à chaque visite, pour qu'une mise à jour du site prenne effet tout de suite.
        cache = "no-cache" if name.endswith(".js") else "public, max-age=86400"
        return FileResponse(STATIC_DIR / name, media_type=ASSETS[name], headers={"Cache-Control": cache})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    @app.get("/robots.txt", include_in_schema=False)
    def robots() -> Response:
        # La page d'accueil et les pages légales peuvent être indexées ; l'application, jamais.
        return Response("User-agent: *\nAllow: /$\nAllow: /legal/\nDisallow: /app\nDisallow: /api/\n",
                        media_type="text/plain")

    # --- Demandes d'accès (page d'accueil, sans compte) --------------------------------

    @app.post("/api/access-requests", status_code=202)
    def request_access(body: AccessRequestCreate, background: BackgroundTasks, request: Request,
                       connection=DB) -> dict:
        request_limit.check(connection, client_ip(request))
        if not body.accept_privacy:
            raise AppError("Acceptez la politique de confidentialité pour envoyer la demande.", 422)
        received = {"ok": True}  # même réponse dans tous les cas : rien n'est révélé sur les comptes
        if body.website:
            return received
        created = access.create_request(connection, body.name, body.email, body.company, body.profile,
                                        body.country, body.message, client_ip(request))
        if created:
            subject, text = access.admin_email(created)
            for row in connection.execute("SELECT email FROM users WHERE is_admin AND disabled_at IS NULL"):
                background.add_task(_send_quietly, settings, row[0], subject, text)
        return received

    # --- Inscription, connexion, compte ---------------------------------------------

    @app.get("/api/auth/status")
    def auth_status(connection=DB) -> dict:
        """Avant toute connexion : existe-t-il déjà un compte (sinon, créer l'administrateur) ?"""
        return {"has_users": accounts.count_users(connection) > 0}

    @app.post("/api/auth/signup", status_code=201)
    def signup(body: SignupRequest, request: Request, connection=DB) -> JSONResponse:
        signup_limit.check(connection, client_ip(request))
        user = accounts.sign_up(connection, body.email, body.password, body.invitation, body.accept_terms)
        accounts.audit(connection, "inscription", user["id"], ip=client_ip(request))
        token = accounts.open_session(connection, user["id"], request.headers.get("user-agent"), client_ip(request))
        return with_session(jsonable(user), token, 201)

    @app.post("/api/auth/login")
    def login(body: LoginRequest, request: Request, connection=DB) -> JSONResponse:
        login_limit.check(connection, client_ip(request))
        try:
            user = accounts.authenticate(connection, body.email, body.password, throttle, client_ip(request),
                                         body.code, settings)
        except accounts.SecondFactorRequired as error:  # l'écran affiche alors le champ du code
            return JSONResponse({"detail": str(error), "needs_code": True}, 401)
        token = accounts.open_session(connection, user["id"], request.headers.get("user-agent"), client_ip(request))
        return with_session(jsonable(user), token)

    @app.post("/api/auth/logout")
    def logout(request: Request, connection=DB) -> JSONResponse:
        accounts.close_session(connection, request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"logged_out": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.post("/api/auth/forgot")
    def forgot(body: ForgotRequest, background: BackgroundTasks, request: Request, connection=DB) -> dict:
        """Toujours la même réponse, et l'e-mail part APRÈS elle : ni le message ni le temps de
        réponse ne disent si l'adresse a un compte. Le jeton est dans le # du lien : le navigateur
        ne l'envoie jamais au serveur dans l'adresse (ni journaux ni en-tête Referer)."""
        forgot_limit.check(connection, client_ip(request))
        found = accounts.request_password_reset(connection, body.email)
        if found is not None:
            user, token = found
            accounts.audit(connection, "lien_reinitialisation", user["id"], ip=client_ip(request))
            subject, text = accounts.reset_email(f"{settings.public_url}/#/reset/{token}")
            background.add_task(_send_quietly, settings, user["email"], subject, text)
        return {"sent": True}

    @app.post("/api/auth/reset")
    def reset(body: ResetRequest, request: Request, connection=DB) -> JSONResponse:
        """Nouveau mot de passe, puis connexion directe (les autres sessions sont fermées). Sauf avec la
        double authentification : le lien reçu par e-mail ne doit pas suffire à entrer, il faut encore
        se connecter avec le code de l'application."""
        reset_limit.check(connection, client_ip(request))
        user = accounts.reset_password(connection, body.token, body.password)  # refusé si le compte est désactivé
        throttle.success(connection, user["email"])  # les échecs de connexion passés ne bloquent plus
        accounts.audit(connection, "mot_de_passe_reinitialise", user["id"], ip=client_ip(request))
        if user["totp_enabled"]:
            return JSONResponse({"changed": True, "needs_login": True})
        token = accounts.open_session(connection, user["id"], request.headers.get("user-agent"), client_ip(request))
        return with_session(jsonable(user), token)

    @app.get("/api/me")
    def me(user=Depends(current_user), connection=DB) -> dict:
        public = {k: v for k, v in user.items() if not k.startswith("llm_") and k not in ("has_own_key", "session_id")}
        return {**public, "usage": accounts.usage_today(connection, user["id"]),
                "pages_total": accounts.total_pages(connection, user["id"]),
                "limits": None if user["is_admin"] else limits,
                "ai_key": key_info(user), "ai_key_enabled": bool(settings.secret_key),
                "ai_providers": ALLOWED_PROVIDERS, "email_enabled": email_enabled,
                "two_factor": {"available": bool(settings.secret_key),
                               "required": bool(user["is_admin"] and settings.admin_2fa_required),
                               "recovery_codes_left": twofactor.recovery_codes_left(connection, user["id"])
                               if user["totp_enabled"] else 0}}

    @app.patch("/api/me")
    def account_settings(body: AccountSettings, user=Depends(current_user), connection=DB) -> dict:
        connection.execute("UPDATE users SET email_reminders = %s WHERE id = %s", (body.email_reminders, user["id"]))
        connection.commit()
        return {"email_reminders": body.email_reminders}

    @app.put("/api/me/ai-key")
    def set_ai_key(body: AiKey, user=Depends(current_user), connection=DB) -> dict:
        """Clé testée par un petit appel, puis enregistrée chiffrée ; jamais renvoyée en entier."""
        saved = save_key(connection, settings, user["id"], body.provider, body.model, body.api_key)
        accounts.audit(connection, "cle_ia_ajoutee", user["id"], detail=body.provider)
        return saved

    # --- Double authentification ---------------------------------------------------------

    @app.post("/api/me/2fa/start")
    def start_two_factor(user=Depends(current_user), connection=DB) -> dict:
        """Nouveau secret et son QR code, à scanner avec l'application ; actif après « confirm »."""
        return twofactor.start(connection, settings, user)

    @app.post("/api/me/2fa/confirm")
    def confirm_two_factor(body: TwoFactorCode, request: Request, user=Depends(current_user),
                           connection=DB) -> dict:
        codes = twofactor.confirm(connection, settings, user, body.code)
        # Les sessions ouvertes avant n'ont pas passé le code : on les ferme (celle-ci reste ouverte).
        closed = accounts.revoke_other_sessions(connection, user["id"], user["session_id"])
        accounts.audit(connection, "double_auth_activee", user["id"], ip=client_ip(request))
        return {"enabled": True, "recovery_codes": codes, "closed_sessions": closed}

    @app.post("/api/me/2fa/disable")
    def disable_two_factor(body: TwoFactorDisable, request: Request, user=Depends(current_user),
                           connection=DB) -> dict:
        """Mot de passe ET code : une session restée ouverte ne suffit pas à retirer la protection."""
        stored = connection.execute("SELECT password_hash FROM users WHERE id = %s", (user["id"],)).fetchone()
        if not accounts.check_password(body.password[:accounts.MAX_PASSWORD_CHARS], stored[0]):
            raise AppError("Mot de passe incorrect.", 403)
        if twofactor.check(connection, settings, user["id"], body.code) is None:
            raise AppError("Code incorrect ou déjà utilisé.", 403)
        twofactor.disable(connection, user["id"])
        accounts.audit(connection, "double_auth_retiree", user["id"], ip=client_ip(request))
        return {"enabled": False}

    @app.delete("/api/me/ai-key")
    def remove_ai_key(user=Depends(current_user), connection=DB) -> dict:
        clear_key(connection, user["id"])
        accounts.audit(connection, "cle_ia_retiree", user["id"])
        return {"deleted": True}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int, user=Depends(current_user), connection=DB) -> dict:
        found = jobs.get_job(connection, job_id)
        if found is None or found["user_id"] != user["id"]:
            raise HTTPException(404, "Tâche introuvable")
        return found

    @app.post("/api/me/password")
    def password(body: PasswordChange, request: Request, user=Depends(current_user), connection=DB) -> dict:
        accounts.change_password(connection, user["id"], body.current, body.new,
                                 keep_token=request.cookies.get(SESSION_COOKIE))
        accounts.audit(connection, "mot_de_passe_change", user["id"], ip=client_ip(request))
        return {"changed": True}

    @app.delete("/api/me")
    def delete_me(body: AccountDelete, request: Request, user=Depends(current_user), connection=DB) -> JSONResponse:
        deleted = accounts.delete_account(connection, user["id"], body.password, storage)
        accounts.audit(connection, "compte_supprime", None, detail=f"compte n°{user['id']}", ip=client_ip(request))
        response = JSONResponse({"deleted": True, "projects": deleted})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/api/me/sessions")
    def sessions(user=Depends(current_user), connection=DB) -> list[dict]:
        return [{**s, "current": s["id"] == user["session_id"]} for s in accounts.list_sessions(connection, user["id"])]

    @app.delete("/api/me/sessions/{session_id}")
    def close_one_session(session_id: int, request: Request, user=Depends(current_user), connection=DB) -> dict:
        if not accounts.revoke_session(connection, user["id"], session_id):
            raise HTTPException(404, "Session introuvable")
        accounts.audit(connection, "session_fermee", user["id"], ip=client_ip(request))
        return {"deleted": session_id}

    @app.post("/api/me/sessions/close-others")
    def close_other_sessions(request: Request, user=Depends(current_user), connection=DB) -> dict:
        """Déconnecter tous les autres appareils (téléphone perdu, ordinateur partagé…)."""
        closed = accounts.revoke_other_sessions(connection, user["id"], user["session_id"])
        accounts.audit(connection, "deconnexion_partout", user["id"], detail=f"{closed} session(s)", ip=client_ip(request))
        return {"closed": closed}

    @app.get("/api/me/export")
    def export_me(request: Request, user=Depends(current_user), connection=DB) -> Response:
        """Toutes les données du compte, en ZIP (droit d'accès et de portabilité)."""
        content = accounts.export_account(connection, user["id"], storage)
        accounts.audit(connection, "export_donnees", user["id"], ip=client_ip(request))
        return Response(content, media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="mes-donnees-plico.zip"'})

    # --- Administration (administrateurs seulement) -------------------------------------

    @app.get("/api/admin/users")
    def admin_users(_admin=Depends(admin_user), connection=DB) -> list[dict]:
        return accounts.list_users(connection)

    @app.post("/api/admin/users/{user_id}/disable")
    def admin_disable(user_id: int, request: Request, admin=Depends(admin_user), connection=DB) -> dict:
        return accounts.set_disabled(connection, user_id, True, admin, client_ip(request))

    @app.post("/api/admin/users/{user_id}/enable")
    def admin_enable(user_id: int, request: Request, admin=Depends(admin_user), connection=DB) -> dict:
        return accounts.set_disabled(connection, user_id, False, admin, client_ip(request))

    @app.post("/api/admin/users/{user_id}/reset-link")
    def admin_reset_link(user_id: int, request: Request, admin=Depends(admin_user), connection=DB) -> dict:
        """Lien « nouveau mot de passe » à transmettre à la personne (si les e-mails ne sont pas configurés)."""
        target = accounts.get_user(connection, user_id)
        if target is None:
            raise HTTPException(404, "Compte introuvable")
        found = accounts.request_password_reset(connection, target["email"])
        if found is None:
            raise AppError("Trop de liens demandés pour ce compte dans l'heure : réessayez plus tard.", 429)
        accounts.audit(connection, "lien_reinitialisation", user_id, admin["id"], "créé par l'administrateur", client_ip(request))
        return {"link": f"{settings.public_url}/#/reset/{found[1]}", "valid_hours": accounts.RESET_HOURS}

    @app.get("/api/admin/status")
    def admin_status(_admin=Depends(admin_user), connection=DB) -> dict:
        return monitoring.service_status(connection, settings)

    @app.get("/api/admin/audit")
    def admin_audit(_admin=Depends(admin_user), connection=DB) -> dict:
        return {"events": accounts.recent_audit(connection, 200), "labels": accounts.AUDIT_EVENTS}

    @app.get("/api/admin/access-requests")
    def access_requests(_admin=Depends(admin_user), connection=DB) -> dict:
        return {"requests": access.list_requests(connection), "profiles": access.PROFILES,
                "email_enabled": email_enabled}

    @app.post("/api/admin/access-requests/{request_id}/invite")
    def accept_request(request_id: int, request: Request, admin=Depends(admin_user), connection=DB) -> dict:
        found, code = access.invite(connection, request_id, admin["id"])
        accounts.audit(connection, "invitation_creee", None, admin["id"], f"demande d'accès de {found['email']}",
                       client_ip(request))
        link = f"{settings.public_url}/app#/inscription/{code}"
        subject, text = access.invitation_email(found, link, accounts.INVITATION_DAYS)
        try:
            emailed = send_mail(settings, found["email"], subject, text)
        except Exception:
            log.exception("Invitation non envoyée à %s", found["email"])
            emailed = False
        # Le lien n'est montré qu'ici : à transmettre soi-même s'il n'est pas parti par e-mail.
        return {"emailed": emailed, "email": found["email"], "code": code, "link": link}

    @app.post("/api/admin/access-requests/{request_id}/decline")
    def decline_request(request_id: int, _admin=Depends(admin_user), connection=DB) -> dict:
        access.decline(connection, request_id)
        return {"declined": request_id}

    @app.get("/api/admin/invitations")
    def invitations(_admin=Depends(admin_user), connection=DB) -> list[dict]:
        return accounts.list_invitations(connection)

    @app.post("/api/admin/invitations", status_code=201)
    def invite(body: InvitationCreate, admin=Depends(admin_user), connection=DB) -> dict:
        code, invitation = accounts.create_invitation(connection, admin["id"], body.note, body.days)
        accounts.audit(connection, "invitation_creee", None, admin["id"], body.note or None)
        return {"code": code, **invitation}  # le code n'est montré qu'ici, une seule fois

    @app.delete("/api/admin/invitations/{invitation_id}")
    def revoke(invitation_id: int, _admin=Depends(admin_user), connection=DB) -> dict:
        if not accounts.revoke_invitation(connection, invitation_id):
            raise HTTPException(404, "Invitation introuvable ou déjà utilisée")
        return {"deleted": invitation_id}

    @app.get("/api/meta")
    def meta() -> dict:
        return {"roles": store.ROLES, "statuses": store.STATUSES, "market_types": store.MARKET_TYPES,
                "task_kinds": actions.KINDS, "document_types": actions.DOCUMENT_TYPES,
                "evaluations": actions.EVALUATIONS, "recommendations": actions.RECOMMENDATIONS,
                "max_upload_mb": MAX_UPLOAD_MB}

    # --- Projets -----------------------------------------------------------------

    @app.get("/api/projects")
    def projects(connection=DB, user=Depends(current_user)) -> list[dict]:
        return store.list_projects(connection, user["id"])

    @app.post("/api/projects", status_code=201)
    def create(body: ProjectCreate, connection=DB, user=Depends(current_user)) -> dict:
        check_status(body.role, body.status)
        return store.create_project(connection, **body.model_dump(exclude_none=True), owner_id=user["id"])

    @app.get("/api/projects/{project_id}")
    def project(project=Depends(project_or_404)) -> dict:
        return project

    @app.patch("/api/projects/{project_id}")
    def update(body: ProjectUpdate, project=Depends(project_or_404), connection=DB):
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
    def remove_project(project=Depends(project_or_404), connection=DB) -> dict:
        for document in store.list_documents(connection, project["id"]):
            storage.delete(pdf_key({**document, "project_id": project["id"]}))
        store.delete_project(connection, project["id"])
        storage.delete_prefix(str(project["id"]))
        return {"deleted": project["id"]}

    # --- Documents ---------------------------------------------------------------

    @app.get("/api/projects/{project_id}/documents")
    def documents(project=Depends(project_or_404), connection=DB) -> list[dict]:
        return store.list_documents(connection, project["id"])

    @app.post("/api/projects/{project_id}/documents", max_body_size=UPLOAD_LIMIT)
    def upload(
        file: UploadFile,
        project=Depends(project_or_404),
        connection=DB,
        embedder=Depends(get_embedder),
        user=Depends(current_user),
    ) -> dict:
        filename = Path(file.filename or "").name.replace("\\", "_")  # retire tout chemin envoyé par le navigateur
        if not filename.lower().endswith(".pdf"):
            raise HTTPException(400, "Seuls les fichiers PDF sont acceptés")
        # Le fichier attend dans un dossier à part : un PDF illisible ne remplace pas un PDF
        # existant. Ce qui se voit vite (vide, abîmé, protégé, trop gros, quota) est refusé tout de
        # suite ; la lecture, l'OCR et l'index se font ensuite dans le worker.
        limit, content = MAX_UPLOAD_MB * 1024 * 1024, bytearray()
        while block := file.file.read(1024 * 1024):
            content += block
            if len(content) > limit:
                raise HTTPException(413, f"Fichier trop volumineux ({MAX_UPLOAD_MB} Mo maximum)")
        content = bytes(content)
        accounts.check_quota(connection, user, "pages", page_count(content), limits)
        staged = jobs.stage_key(project["id"], filename)
        storage.write(staged, content)
        return start(connection, user, project["id"], "import", {"staged": staged, "filename": filename})

    @app.delete("/api/documents/{document_id}")
    def remove_document(document_id: int, connection=DB, user=Depends(current_user)) -> dict:
        document = owned(store.get_document(connection, document_id), "Document introuvable", connection, user)
        key = pdf_key(document)
        store.delete_document(connection, document_id)
        storage.delete(key)
        return {"deleted": document_id}

    @app.get("/api/documents/{document_id}/file")
    def pdf_file(document_id: int, connection=DB, user=Depends(current_user)) -> Response:
        document = owned(store.get_document(connection, document_id), "Fichier PDF introuvable", connection, user)
        return file_response(pdf_key(document), "Fichier PDF introuvable", media_type="application/pdf", inline=True)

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
        connection=DB,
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
    async def ask(project_id: int, request: SearchRequest, http: Request, embedder=Depends(get_embedder)):
        return await anyio.to_thread.run_sync(answer_now, project_id, request, http, embedder, limiter=ai_threads)

    def answer_now(project_id: int, request: SearchRequest, http: Request, embedder: Embedder) -> dict:
        # Sans connexion prêtée pour toute la requête : elle n'est empruntée que pour vérifier, chercher
        # et enregistrer, et rendue pendant les deux appels au modèle (reformulation, réponse).
        with borrow() as connection:
            user = current_user(http, connection)
            project = owned_project(connection, project_id, user)
            store.check_index(connection, embedder.name, embedder.dimension)
            generator, own_key = generators.for_user(connection, user["id"])
            if not own_key:
                accounts.check_quota(connection, user, "ia", 1, limits)
            messages = conversation_messages(project, request.conversation_id, connection)
        standalone, answer = answer_in_conversation(
            borrow, request.query, history_from_messages(messages), embedder, generator,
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
        with borrow() as connection:
            if not own_key:
                accounts.record_usage(connection, user["id"], "ia")
            return reply(project, request, payload, answer.text, connection)

    @app.post("/api/projects/{project_id}/agent")
    def agent(
        request: SearchRequest,
        project=Depends(project_or_404),
        connection=DB,
        embedder=Depends(checked_embedder),
        user=Depends(current_user),
    ) -> StreamingResponse:
        """L'agent mène sa recherche ; chaque étape est envoyée dès qu'elle commence et finit.

        Réponse en flux (une ligne JSON par événement : step, note, puis answer ou error) :
        l'écran montre ce que fait l'agent au lieu d'une attente muette de 10 à 30 s.
        """
        generator, own_key = generators.for_user(connection, user["id"])
        if not own_key:  # avant le flux : vraie erreur 429
            accounts.check_quota(connection, user, "ia", 1, limits)
        history = history_from_messages(conversation_messages(project, request.conversation_id, connection))

        def events() -> Iterator[str]:
            # Le flux part après la fin de la requête : il a sa propre connexion à la base.
            # Pas de connexion gardée pendant la conversation : chaque outil emprunte la sienne et
            # la rend aussitôt, pour que l'attente du modèle n'immobilise pas la réserve.
            try:
                toolbox = ProjectToolbox(borrow, project["id"], embedder, request.document_id, min(request.k, 12))
                system = system_instruction(project, toolbox.documents, profile=toolbox.profile)
                for event in run_agent(request.query, history, generator, toolbox, system):
                    if event["type"] == "answer":
                        payload = {key: value for key, value in event.items() if key != "type"}
                        # Enregistrée seulement une fois la réponse obtenue, comme pour /ask.
                        with borrow() as stream_connection:
                            conversation_id = store.save_exchange(
                                stream_connection, project["id"], request.conversation_id,
                                request.query, payload["answer"], payload)
                            actions.link_conversation(stream_connection,
                                                      [p["id"] for p in payload["proposals"]], conversation_id)
                            if not own_key:
                                accounts.record_usage(stream_connection, user["id"], "ia")
                        event = {"type": "answer", "conversation_id": conversation_id, **payload}
                    yield _ndjson(event)
            except Exception as error:  # le statut HTTP est déjà parti : l'erreur devient un événement
                app_error = explain(error)
                if app_error is not None:
                    log.warning("%s : %s", type(error).__name__, error)
                yield _ndjson({"type": "error", "detail": str(app_error) if app_error else _unexpected(error)})

        return StreamingResponse(in_ai_threads(events()), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # --- Actions : propositions de l'agent et suivi du projet -----------------------
    # L'agent ne fait que proposer ; ces routes, appelées par un clic de l'utilisateur,
    # sont les seules à créer ou modifier des tâches.

    def proposal_or_404(proposal_id: int, connection=DB, user=Depends(current_user)) -> dict:
        return owned(actions.get_proposal(connection, proposal_id), "Proposition introuvable", connection, user)

    def task_or_404(task_id: int, connection=DB, user=Depends(current_user)) -> dict:
        return owned(actions.get_task(connection, task_id), "Tâche introuvable", connection, user)

    @app.get("/api/projects/{project_id}/proposals")
    def proposals(project=Depends(project_or_404), connection=DB) -> list[dict]:
        return actions.list_proposals(connection, project["id"])

    @app.post("/api/proposals/{proposal_id}/accept")
    def accept(body: AcceptRequest, proposal=Depends(proposal_or_404), connection=DB) -> dict:
        return actions.decide_proposal(connection, proposal["id"], True, body.items, body.title,
                                       body.content, body.decision, body.note)

    @app.post("/api/proposals/{proposal_id}/reject")
    def reject(proposal=Depends(proposal_or_404), connection=DB) -> dict:
        return actions.decide_proposal(connection, proposal["id"], False)

    @app.get("/api/projects/{project_id}/tasks")
    def tasks(project=Depends(project_or_404), connection=DB) -> list[dict]:
        return actions.list_tasks(connection, project["id"])

    @app.post("/api/projects/{project_id}/tasks", status_code=201)
    def add_task(body: TaskCreate, project=Depends(project_or_404), connection=DB) -> dict:
        if body.kind == "echeance" and body.due_at is None:
            raise HTTPException(422, "Une échéance doit avoir une date")
        return actions.create_task(connection, project["id"], body.kind, body.label.strip(), body.due_at)

    @app.patch("/api/tasks/{task_id}")
    def edit_task(body: TaskUpdate, task=Depends(task_or_404), connection=DB) -> dict:
        fields = body.model_dump(exclude_unset=True)
        fields = {k: v for k, v in fields.items() if v is not None or k == "due_at"}
        if (fields.get("kind", task["kind"]) == "echeance"
                and (fields["due_at"] if "due_at" in fields else task["due_at"]) is None):
            raise HTTPException(422, "Une échéance doit avoir une date")
        return actions.update_task(connection, task["id"], **fields)

    @app.delete("/api/tasks/{task_id}")
    def remove_task(task=Depends(task_or_404), connection=DB) -> dict:
        actions.delete_task(connection, task["id"])
        return {"deleted": task["id"]}

    def draft_or_404(draft_id: int, connection=DB, user=Depends(current_user)) -> dict:
        return owned(actions.get_draft(connection, draft_id), "Document introuvable", connection, user)

    @app.get("/api/projects/{project_id}/drafts")
    def drafts(project=Depends(project_or_404), connection=DB) -> list[dict]:
        return actions.list_drafts(connection, project["id"])

    @app.get("/api/projects/{project_id}/decision")
    def decision(project=Depends(project_or_404), connection=DB) -> dict | None:
        return actions.latest_decision(connection, project["id"])

    @app.patch("/api/drafts/{draft_id}")
    def edit_draft(body: DraftUpdate, draft=Depends(draft_or_404), connection=DB) -> dict:
        return actions.update_draft(connection, draft["id"], body.title, body.content)

    @app.delete("/api/drafts/{draft_id}")
    def remove_draft(draft=Depends(draft_or_404), connection=DB) -> dict:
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
    def profile(connection=DB, user=Depends(current_user)) -> dict:
        return actions.get_profile(connection, user["id"])

    @app.put("/api/profile")
    def save_profile(body: Profile, connection=DB, user=Depends(current_user)) -> dict:
        return actions.save_profile(connection, user["id"],
                                    **{k: (v or "").strip() for k, v in body.model_dump().items()})

    # --- Veille : les avis en ligne qui correspondent à l'entreprise ---------------------

    @app.get("/api/veille")
    def watch(user=Depends(current_user), connection=DB) -> dict:
        profile = actions.get_profile(connection, user["id"])
        return {"matches": veille.matches(connection, user["id"]), "sources": veille.source_status(connection),
                "settings": {"enabled": profile["watch_enabled"], "countries": profile["watch_countries"],
                             "keywords": profile["watch_keywords"], "email": profile["watch_email"]},
                "email_enabled": email_enabled,
                "has_profile": bool(veille.watch_text(profile).strip()), "countries": list(veille.COUNTRIES),
                "alerts": {"address": alerts.alert_address(settings, alerts.ensure_token(connection, user["id"]))
                           if settings.alert_address else None,
                           "mailbox": bool(settings.imap_host), "recent": alerts.recent_alerts(connection, user["id"])}}

    def _alert_job(connection, user: dict, payload: dict) -> JSONResponse:
        _generator, own_key = generators.for_user(connection, user["id"])
        if not own_key:
            accounts.check_quota(connection, user, "ia", 1, limits)
            accounts.record_usage(connection, user["id"], "ia")
        return start(connection, user, None, "alert_import", payload)

    @app.post("/api/veille/alerts")
    def paste_alert(body: PastedAlert, user=Depends(current_user), connection=DB) -> JSONResponse:
        """Alerte collée depuis sa messagerie : avis extraits (privés), puis triés pour ce compte."""
        return _alert_job(connection, user, {"text": body.text})

    @app.post("/api/veille/alerts/file", max_body_size=UPLOAD_LIMIT)
    def upload_alert(file: UploadFile, user=Depends(current_user), connection=DB) -> JSONResponse:
        """Fichier .eml (« Enregistrer le message » dans la messagerie)."""
        raw = file.file.read(alerts.MAX_EMAIL_BYTES + 1)
        if len(raw) > alerts.MAX_EMAIL_BYTES:
            raise HTTPException(413, "E-mail trop volumineux (2 Mo au plus)")
        return _alert_job(connection, user, {"raw": raw.decode("utf-8", errors="replace")})

    @app.post("/api/veille/alerts/address")
    def renew_alert_address(user=Depends(current_user), connection=DB) -> dict:
        """Nouvelle adresse d'alertes : l'ancienne ne marche plus (si elle a été divulguée)."""
        return {"address": alerts.alert_address(settings, alerts.ensure_token(connection, user["id"], renew=True))}

    @app.put("/api/veille/settings")
    def watch_settings(body: WatchSettings, user=Depends(current_user), connection=DB) -> dict:
        unknown = [c for c in body.countries if c not in veille.COUNTRIES]
        if unknown:
            raise HTTPException(422, f"Pays inconnus : {', '.join(unknown)}")
        profile = actions.save_watch(connection, user["id"], body.enabled, body.countries,
                                     (body.keywords or "").strip(), body.email)
        return {"enabled": profile["watch_enabled"], "countries": profile["watch_countries"],
                "keywords": profile["watch_keywords"], "email": profile["watch_email"]}

    @app.post("/api/veille/refresh")
    def watch_refresh(user=Depends(current_user), connection=DB) -> JSONResponse:
        """Veille tout de suite (sinon : chaque matin) : nouveaux avis, puis tri pour ce compte."""
        profile = actions.get_profile(connection, user["id"])
        if not profile["watch_enabled"] or not veille.watch_text(profile).strip():
            raise AppError("Activez la veille et présentez votre entreprise dans « Mon entreprise » d'abord.", 422)
        _generator, own_key = generators.for_user(connection, user["id"])
        if not own_key:
            accounts.check_quota(connection, user, "ia", 1, limits)
            accounts.record_usage(connection, user["id"], "ia")
        return start(connection, user, None, "veille", {})

    @app.post("/api/veille/{notice_id}/project", status_code=201)
    def watch_project(notice_id: int, user=Depends(current_user), connection=DB) -> dict:
        """Avis -> projet : informations reprises de l'avis, avis importé comme premier document,
        deux premières tâches au suivi. Un clic de l'utilisateur : rien n'est fait sans lui."""
        match = connection.execute("SELECT project_id FROM notice_matches WHERE user_id = %s AND notice_id = %s",
                                   (user["id"], notice_id)).fetchone()
        notice = veille.get_notice(connection, notice_id) if match else None
        if notice is None:
            raise HTTPException(404, "Avis introuvable")
        existing = store.get_project(connection, match[0]) if match[0] else None
        if existing and existing["owner_id"] == user["id"]:
            return {"project": existing, "job": None, "existing": True}  # déjà créé : on l'ouvre
        accounts.check_quota(connection, user, "pages", 2, limits)
        project = store.create_project(
            connection, owner_id=user["id"], name=notice["title"][:200], role="soumissionnaire", market_type="public",
            reference=(notice["reference"] or "")[:200] or None, organization=(notice["buyer"] or "")[:300] or None,
            deadline=notice["deadline"],
            notes=f"Créé depuis la veille ({veille.SOURCES.get(notice['source'], notice['source'])}) : {notice['url']}")
        if notice["deadline"]:
            actions.create_task(connection, project["id"], "echeance", "Date limite de dépôt des offres", notice["deadline"])
        actions.create_task(connection, project["id"], "tache", "Obtenir le dossier d'appel d'offres complet (DAO)"
                            + (f" auprès de {notice['buyer']}" if notice["buyer"] else ""))
        connection.execute("UPDATE notice_matches SET project_id = %s WHERE user_id = %s AND notice_id = %s",
                           (project["id"], user["id"], notice_id))
        connection.commit()
        job = queue(connection, user, project["id"], "notice_import", {"notice_id": notice_id})
        return {"project": store.get_project(connection, project["id"]), "job": job, "existing": False}

    @app.post("/api/veille/{notice_id}/dismiss")
    def watch_dismiss(notice_id: int, user=Depends(current_user), connection=DB) -> dict:
        updated = connection.execute("UPDATE notice_matches SET dismissed = true WHERE user_id = %s AND notice_id = %s",
                                     (user["id"], notice_id)).rowcount
        connection.commit()
        if not updated:
            raise HTTPException(404, "Avis introuvable")
        return {"dismissed": notice_id}

    # --- Dossier de réponse : « Mes pièces » et l'onglet Dossier de chaque projet ----------

    def company_document_or_404(document_id: int, user=Depends(current_user), connection=DB) -> dict:
        found = dossier.get_company_document(connection, document_id)
        if found is None or found["user_id"] != user["id"]:
            raise HTTPException(404, "Pièce introuvable")
        return found

    def _date(value: str | None) -> date | None:
        try:
            return date.fromisoformat(value) if value else None
        except ValueError as error:
            raise HTTPException(422, "Date invalide (format AAAA-MM-JJ)") from error

    @app.get("/api/company-documents")
    def company_documents(user=Depends(current_user), connection=DB) -> dict:
        return {"documents": dossier.list_company_documents(connection, user["id"]), "kinds": dossier.DOCUMENT_KINDS}

    @app.post("/api/company-documents", status_code=201, max_body_size=UPLOAD_LIMIT)
    def add_company_document(file: UploadFile, kind: str = Form(...), label: str = Form(""),
                             issued_on: str = Form(""), expires_on: str = Form(""),
                             user=Depends(current_user), connection=DB) -> dict:
        return dossier.add_company_document(connection, storage, user["id"], kind, label, file.filename or "piece",
                                            file.file, _date(issued_on), _date(expires_on))

    @app.patch("/api/company-documents/{document_id}")
    def edit_company_document(body: CompanyDocumentUpdate, document=Depends(company_document_or_404),
                              connection=DB) -> dict:
        return dossier.update_company_document(connection, document["id"], **body.model_dump(exclude_unset=True))

    @app.delete("/api/company-documents/{document_id}")
    def remove_company_document(document=Depends(company_document_or_404), connection=DB) -> dict:
        dossier.delete_company_document(connection, storage, document)
        return {"deleted": document["id"]}

    @app.get("/api/company-documents/{document_id}/file")
    def company_document_file(document=Depends(company_document_or_404)) -> Response:
        return file_response(dossier.company_key(document), "Fichier introuvable", filename=document["filename"])

    @app.get("/api/projects/{project_id}/dossier")
    def bid_dossier(project=Depends(project_or_404), connection=DB) -> dict:
        return {**dossier.readiness(connection, project), "status_labels": dossier.STATUS_LABELS}

    def provider_or_404(provider_id: int, user=Depends(current_user), connection=DB) -> dict:
        provider = dossier.get_provider(connection, provider_id)
        task = actions.get_task(connection, provider["task_id"]) if provider else None
        owned(task, "Document introuvable", connection, user)
        return {**provider, "project_id": task["project_id"]}

    @app.post("/api/tasks/{task_id}/providers", status_code=201)
    def add_piece_provider(body: PieceProvider, task=Depends(task_or_404), user=Depends(current_user),
                           connection=DB) -> dict:
        """L'utilisateur ajoute un document à une pièce exigée (une pièce peut en demander plusieurs)."""
        if (body.company_document_id is None) == (body.draft_id is None):
            raise HTTPException(422, "Choisissez une pièce ou un document rédigé.")
        if body.company_document_id is not None:
            found = dossier.get_company_document(connection, body.company_document_id)
            if found is None or found["user_id"] != user["id"]:
                raise HTTPException(404, "Pièce introuvable")
        if body.draft_id is not None:
            draft = actions.get_draft(connection, body.draft_id)
            if draft is None or draft["project_id"] != task["project_id"]:
                raise HTTPException(404, "Document introuvable")
        provider_id = dossier.add_provider(connection, task["id"], body.company_document_id, body.draft_id)
        return dossier.get_provider(connection, provider_id)

    @app.delete("/api/providers/{provider_id}")
    def remove_piece_provider(provider=Depends(provider_or_404), connection=DB) -> dict:
        dossier.remove_provider(connection, storage, provider["project_id"], provider)
        return {"deleted": provider["id"]}

    @app.post("/api/providers/{provider_id}/confirm")
    def confirm_piece_provider(provider=Depends(provider_or_404), connection=DB) -> dict:
        """L'utilisateur confirme une suggestion de l'IA."""
        dossier.confirm_provider(connection, provider["id"])
        return dossier.get_provider(connection, provider["id"])

    @app.put("/api/tasks/{task_id}/requirement")
    def piece_requirement(body: PieceRequirement, task=Depends(task_or_404), connection=DB) -> dict:
        """Correction à la main du nombre de documents exigés (ou de leur durée de validité)."""
        dossier.set_required(connection, task["id"], body.required_count, body.validity_months)
        return actions.get_task(connection, task["id"])

    @app.post("/api/tasks/{task_id}/attachment", status_code=201, max_body_size=UPLOAD_LIMIT)
    def attach_file(file: UploadFile, task=Depends(task_or_404), connection=DB) -> dict:
        provider_id = dossier.save_attachment(connection, storage, task["project_id"], task["id"],
                                              file.filename or "fichier", file.file)
        return dossier.get_provider(connection, provider_id)

    @app.post("/api/projects/{project_id}/dossier/suggest")
    def suggest_dossier(project=Depends(project_or_404), user=Depends(current_user),
                        connection=DB) -> JSONResponse:
        _generator, own_key = generators.for_user(connection, user["id"])
        if not own_key:
            accounts.check_quota(connection, user, "ia", 1, limits)
        return start(connection, user, project["id"], "bid_match", {})

    @app.get("/api/projects/{project_id}/dossier.zip")
    def dossier_zip(project=Depends(project_or_404), connection=DB) -> Response:
        """Le dossier à déposer : bordereau, puis les pièces numérotées dans l'ordre de la checklist."""
        content = dossier.export_zip(connection, project, storage)
        name = re.sub(r"[^A-Za-z0-9]+", "-", project["name"]).strip("-")[:50] or "dossier"
        return Response(content, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="dossier-{name}.zip"'})

    @app.post("/api/projects/{project_id}/deposit")
    def deposit(project=Depends(project_or_404), connection=DB) -> dict:
        """L'utilisateur déclare avoir déposé son offre (Plico ne dépose jamais lui-même)."""
        if project["role"] != "soumissionnaire":
            raise HTTPException(422, "Le dépôt concerne les projets où vous répondez à un appel d'offres.")
        connection.execute("UPDATE projects SET submitted_at = now(), status = 'soumis', updated_at = now() "
                           "WHERE id = %s", (project["id"],))
        connection.commit()
        return store.get_project(connection, project["id"])

    @app.get("/api/upcoming")
    def upcoming(days: int = 30, connection=DB, user=Depends(current_user)) -> list[dict]:
        """Rappels : échéances en retard ou à venir, tous les projets du compte."""
        return actions.upcoming(connection, max(1, min(days, 365)), user["id"])

    # --- Fiche de synthèse ---------------------------------------------------------

    @app.get("/api/projects/{project_id}/fiche")
    def fiche(project=Depends(project_or_404), connection=DB) -> dict:
        return {"fiche": store.get_fiche(connection, project["id"]), "labels": LABELS}

    @app.post("/api/projects/{project_id}/fiche")
    def generate_fiche(
        project=Depends(project_or_404),
        connection=DB,
        _embedder=Depends(checked_embedder),  # index cohérent : vérifié avant de mettre en file
        user=Depends(current_user),
    ) -> JSONResponse:
        if not store.list_documents(connection, project["id"]):
            raise AppError("Ajoutez d'abord des documents au projet pour générer sa fiche.")
        _generator, own_key = generators.for_user(connection, user["id"])
        if not own_key:
            accounts.check_quota(connection, user, "ia", 1, limits)
        return start(connection, user, project["id"], "fiche", {})

    # --- Conversations -----------------------------------------------------------

    @app.get("/api/projects/{project_id}/conversations")
    def conversations(project=Depends(project_or_404), connection=DB) -> list[dict]:
        return store.list_conversations(connection, project["id"])

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: int, connection=DB, user=Depends(current_user)) -> dict:
        found = owned(store.get_conversation(connection, conversation_id), "Conversation introuvable", connection, user)
        return {**found, "messages": store.list_messages(connection, conversation_id)}

    @app.delete("/api/conversations/{conversation_id}")
    def remove_conversation(conversation_id: int, connection=DB, user=Depends(current_user)) -> dict:
        owned(store.get_conversation(connection, conversation_id), "Conversation introuvable", connection, user)
        store.delete_conversation(connection, conversation_id)
        return {"deleted": conversation_id}

    # Ajouté en dernier, donc exécuté en premier : l'adresse du visiteur est fixée avant tout le
    # reste (limites par IP, journal de sécurité).
    if trust_proxy:
        app.add_middleware(TrustedProxy, hops=settings.proxy_hops)
    return app
