import hashlib
import math
import os
import re

import pymupdf
import pytesseract
import pytest

from plico.chunking import MAX_CHARS, chunk_pages
from plico.db import _migration_1, connect, create_project, init_schema, list_projects
from plico.embeddings import normalize
from plico.ingest import ingest_pdf
from plico.pdf import Page, read_pdf
from plico.retrieve import hybrid_search

DIM = 256


class HashEmbedder:
    """Faux embedder local : permet de tester sans clé API ni réseau."""

    name = "test/hash"
    dimension = DIM

    def embed_query(self, text):
        vector = [0.0] * DIM
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
        return normalize(vector) if any(vector) else [1.0] + [0.0] * (DIM - 1)

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]

    def embed_queries(self, texts):
        return [self.embed_query(text) for text in texts]


PAGES = [
    "Article 1 : Objet\nLe présent appel d'offres porte sur la maintenance du parc informatique.",
    "Article 5 : Caution provisoire\nLa caution provisoire est fixée à 25 000 dirhams.",
    "Article 9 : Date limite\nLes plis doivent être déposés avant le 15 décembre 2026 à 10 heures.",
]


@pytest.fixture
def sample_pdf(tmp_path):
    path = tmp_path / "rc.pdf"
    document = pymupdf.open()
    for text in PAGES:
        page = document.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 300), text, fontsize=12)
    document.save(path)
    return path


def test_read_pdf_keeps_page_numbers(sample_pdf):
    pages = read_pdf(sample_pdf)
    assert [page.number for page in pages] == [1, 2, 3]
    assert "25 000" in pages[1].text
    assert not any(page.ocr for page in pages)


def _tesseract_installed() -> bool:
    try:
        pytesseract.get_tesseract_version()
        return True
    except pytesseract.TesseractNotFoundError:
        return False


@pytest.mark.skipif(not _tesseract_installed(), reason="Tesseract (OCR) n'est pas installé")
def test_scanned_page_uses_ocr(tmp_path):
    text_pdf = pymupdf.open()
    page = text_pdf.new_page()
    page.insert_textbox(
        pymupdf.Rect(50, 50, 550, 300), "CAUTION PROVISOIRE VINGT CINQ MILLE DIRHAMS", fontsize=24
    )
    pixmap = page.get_pixmap(dpi=200)
    scanned = pymupdf.open()
    target = scanned.new_page()
    target.insert_image(target.rect, pixmap=pixmap)
    path = tmp_path / "scan.pdf"
    scanned.save(path)

    pages = read_pdf(path)
    assert pages[0].ocr
    assert "CAUTION" in pages[0].text.upper()


def test_chunks_stay_on_their_page_and_section():
    pages = [Page(number=index, text=text, ocr=False) for index, text in enumerate(PAGES, 1)]
    chunks = chunk_pages(pages)
    caution = next(chunk for chunk in chunks if "25 000" in chunk.content)
    assert caution.page == 2
    assert caution.section == "Article 5 : Caution provisoire"


def test_long_text_is_split_within_limit():
    words = " ".join(f"mot{index}" for index in range(2000))
    chunks = chunk_pages([Page(number=4, text=words, ocr=False)])
    assert len(chunks) > 1
    assert all(len(chunk.content) <= MAX_CHARS for chunk in chunks)
    assert all(chunk.page == 4 for chunk in chunks)


def test_normalize():
    assert math.isclose(sum(v * v for v in normalize([3.0, 4.0])), 1.0)


needs_db = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="PostgreSQL non configuré")


def fresh_db():
    """Base de test vide, au schéma courant. Efface TOUTES les données de TEST_DATABASE_URL.

    Si la base est déjà au dernier schéma, on la vide (TRUNCATE, rapide) ; sinon on la reconstruit."""
    from plico.db import SCHEMA_VERSION, close_pools

    close_pools()  # les connexions gardées par le serveur web ne doivent pas survivre à une base reconstruite
    connection = connect(os.environ["TEST_DATABASE_URL"])
    try:
        version = connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    except Exception:
        connection.rollback()
        version = None
    # Un test de réindexation change la dimension des vecteurs : dans ce cas, on reconstruit.
    dims = {row[0] for row in connection.execute(
        "SELECT a.atttypmod FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "WHERE c.relname IN ('chunks', 'notices') AND a.attname = 'embedding'")} if version else set()
    if version == SCHEMA_VERSION and dims == {DIM}:
        tables = [row[0] for row in connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'")]
        connection.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")
        connection.commit()
        return connection
    connection.execute("DROP TABLE IF EXISTS recovery_codes, rate_limits, access_requests, audit_log, alert_emails, task_providers, company_documents, notice_matches, "
                       "notices, source_state, password_resets, reminder_log, jobs, usage_events, profiles, invitations, "
                       "sessions, company_profile, drafts, tasks, proposals, index_info, fiches, messages, conversations, "
                       "chunks, documents, projects, users, schema_migrations CASCADE")
    connection.commit()
    init_schema(connection, DIM)
    return connection


@needs_db
def test_hybrid_search_reingest_and_project_isolation(sample_pdf):
    with fresh_db() as connection:
        embedder = HashEmbedder()
        project = create_project(connection, name="Maintenance informatique")
        other_project = create_project(connection, name="Autre appel d'offres")

        first = ingest_pdf(connection, sample_pdf, embedder, project["id"])
        second = ingest_pdf(connection, sample_pdf, embedder, project["id"])
        assert first["document_id"] == second["document_id"]
        count = connection.execute("SELECT count(*) FROM chunks").fetchone()[0]
        assert count == first["chunks"]

        query = "Quel est le montant de la caution provisoire ?"
        vector = embedder.embed_query(query)
        results = hybrid_search(connection, query, vector, limit=2, project_id=project["id"])
        assert results[0].page == 2
        assert results[0].filename == "rc.pdf"

        stop_words_only = hybrid_search(connection, "le la de", embedder.embed_query("le la de"))
        assert stop_words_only

        assert hybrid_search(connection, query, vector, document_id=first["document_id"] + 99) == []
        # Un autre projet ne voit jamais les documents du premier.
        assert hybrid_search(connection, query, vector, project_id=other_project["id"]) == []

        # Le même PDF peut être ajouté à un autre projet : c'est un document distinct.
        copy = ingest_pdf(connection, sample_pdf, embedder, other_project["id"])
        assert copy["document_id"] != first["document_id"]
        assert hybrid_search(connection, query, vector, project_id=other_project["id"])


@needs_db
def test_migration_moves_old_documents_into_a_project():
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        connection.execute("DROP TABLE IF EXISTS recovery_codes, rate_limits, access_requests, audit_log, alert_emails, task_providers, company_documents, notice_matches, notices, source_state, password_resets, reminder_log, jobs, usage_events, profiles, invitations, sessions, company_profile, "
                       "drafts, tasks, proposals, index_info, fiches, messages, conversations, chunks, documents, "
                       "projects, users, schema_migrations CASCADE")
        # Schéma d'avant les projets, avec un document déjà indexé.
        connection.execute(_migration_1(DIM))
        connection.execute(
            "INSERT INTO documents (filename, sha256, page_count) VALUES ('ancien.pdf', 'abc', 3)"
        )
        connection.commit()

        assert init_schema(connection, DIM) == list(range(1, 21))
        projects = list_projects(connection)
        assert [p["name"] for p in projects] == ["Documents importés"]
        assert projects[0]["document_count"] == 1
        assert init_schema(connection, DIM) == []  # rien à refaire au second lancement


# --- Génération de réponse ---------------------------------------------------

from plico.answer import NOT_FOUND, answer_question, build_prompt, cited_numbers
from plico.retrieve import SearchResult


class FakeGenerator:
    """Faux LLM : enregistre le prompt reçu et renvoie une réponse fixe."""

    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def generate(self, system, prompt):
        self.prompts.append(prompt)
        return self.reply


def test_build_prompt_numbers_sources_with_page():
    sources = [
        SearchResult("rc.pdf", 2, "Article 5 : Caution provisoire", "La caution est de 25 000.", 1.0),
        SearchResult("cps.pdf", 7, None, "Délai d'exécution : 3 mois.", 0.5),
    ]
    prompt = build_prompt("Montant de la caution ?", sources)
    assert '<source id="1" document="rc.pdf" page="2 | Article 5 : Caution provisoire">' in prompt
    assert '<source id="2" document="cps.pdf" page="7">' in prompt
    assert prompt.endswith("Question : Montant de la caution ?")


def test_cited_numbers_dedup_and_ignore_unknown():
    text = "Caution de 25 000 [1][3]. Délai de 3 mois [2, 1]. Voir aussi [9]."
    assert cited_numbers(text, source_count=3) == [1, 3, 2]


@needs_db
def test_answer_question_end_to_end(sample_pdf):
    with fresh_db() as connection:
        embedder = HashEmbedder()
        project = create_project(connection, name="AO test")
        document_id = ingest_pdf(connection, sample_pdf, embedder, project["id"])["document_id"]

        generator = FakeGenerator("La caution provisoire est de 25 000 dirhams [1].")
        answer = answer_question(
            connection, "Quel est le montant de la caution provisoire ?", embedder, generator,
            project_id=project["id"],
        )
        assert "25 000 dirhams" in generator.prompts[0]
        assert answer.cited == [1]
        assert answer.sources[0].page == 2

        empty = FakeGenerator("ne doit pas être appelé")
        missing = answer_question(
            connection, "caution", embedder, empty, document_id=document_id + 99
        )
        assert missing.text == NOT_FOUND and empty.prompts == []


# --- Interface web -----------------------------------------------------------


def web_client(tmp_path, generator=None, with_fakes=True):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    with fresh_db() as connection:  # un compte de test, connecté : toutes les routes l'exigent
        create_user(connection, TEST_EMAIL, TEST_PASSWORD)
    settings = Settings(os.environ["TEST_DATABASE_URL"], llm_model="fake", llm_api_key="",
                        embedding_model="gemini-embedding-001", embedding_dim=DIM)
    pdf_dir = tmp_path / "pdfs"
    app = create_app(settings, pdf_dir=pdf_dir, inline_jobs=True) if not with_fakes else create_app(
        settings, HashEmbedder(), generator, pdf_dir, inline_jobs=True)
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"email": TEST_EMAIL, "password": TEST_PASSWORD}).status_code == 200
    return client, pdf_dir


TEST_EMAIL, TEST_PASSWORD = "test@plico.local", "mot-de-passe-de-test"


def create_user(connection, email, password, is_admin=False):
    from plico.accounts import create_user as create

    return create(connection, email, password, is_admin)


@needs_db
def test_web_projects_crud_and_validation(tmp_path):
    client, _ = web_client(tmp_path)
    assert client.get("/api/meta").json()["statuses"]["acheteur"][0] == "en_redaction"

    created = client.post("/api/projects", json={
        "name": "Fournitures de bureau", "reference": "AO 12/2026", "organization": "Commune X",
        "deadline": "2026-12-15T10:00:00+00:00",
    })
    assert created.status_code == 201, created.text
    project = created.json()
    assert (project["role"], project["status"], project["document_count"]) == (
        "soumissionnaire", "en_preparation", 0)

    pid = project["id"]
    assert client.patch(f"/api/projects/{pid}", json={"status": "soumis"}).json()["status"] == "soumis"
    # Statut d'acheteur sur un projet de soumissionnaire : refusé.
    assert client.patch(f"/api/projects/{pid}", json={"status": "publie"}).status_code == 422
    # Changer de rôle remet un statut valide pour ce rôle.
    switched = client.patch(f"/api/projects/{pid}", json={"role": "acheteur"}).json()
    assert (switched["role"], switched["status"]) == ("acheteur", "en_redaction")
    # null efface une date, mais pas le nom.
    cleared = client.patch(f"/api/projects/{pid}", json={"deadline": None, "name": None}).json()
    assert cleared["deadline"] is None and cleared["name"] == "Fournitures de bureau"

    assert client.post("/api/projects", json={"name": ""}).status_code == 422
    assert client.get("/api/projects/99999").status_code == 404
    assert [p["id"] for p in client.get("/api/projects").json()] == [pid]


@needs_db
def test_web_upload_ask_and_delete_inside_a_project(sample_pdf, tmp_path):
    generator = FakeGenerator("La caution provisoire est de 25 000 dirhams [1].")
    client, pdf_dir = web_client(tmp_path, generator)
    assert "Plico" in client.get("/").text

    pid = client.post("/api/projects", json={"name": "Maintenance"}).json()["id"]
    other = client.post("/api/projects", json={"name": "Vide"}).json()["id"]
    with sample_pdf.open("rb") as f:
        uploaded = client.post(f"/api/projects/{pid}/documents",
                               files={"file": ("rc.pdf", f, "application/pdf")})
    # Import en arrière-plan : la réponse est une tâche (exécutée ici dans la requête, en test).
    assert uploaded.status_code == 202, uploaded.text
    assert uploaded.json()["status"] == "done" and uploaded.json()["kind"] == "import"
    document_id = uploaded.json()["result"]["document_id"]
    assert not (pdf_dir / str(pid) / ".incoming").exists() or not any((pdf_dir / str(pid) / ".incoming").iterdir())
    assert (pdf_dir / str(pid) / "rc.pdf").is_file()  # rangé dans le dossier du projet
    assert client.get(f"/api/projects/{pid}/documents").json()[0]["filename"] == "rc.pdf"
    assert client.get(f"/api/projects/{other}/documents").json() == []
    assert client.get(f"/api/documents/{document_id}/file").content.startswith(b"%PDF")

    question = {"query": "Montant de la caution provisoire ?"}
    answer = client.post(f"/api/projects/{pid}/ask", json=question).json()
    assert answer["cited"] == [1]
    assert answer["sources"][0]["page"] == 2
    assert [(c["text"], c["status"]) for c in answer["checks"]] == [("25 000", "ok")]
    assert answer["sources"][0]["document_id"] == document_id

    # Le projet vide ne voit pas les documents de l'autre.
    empty = client.post(f"/api/projects/{other}/ask", json=question).json()
    assert empty["sources"] == [] and empty["answer"] == NOT_FOUND

    search = client.post(f"/api/projects/{pid}/search", json={"query": "caution", "k": 2}).json()
    assert search["sources"][0]["page"] == 2

    bad = client.post(f"/api/projects/{pid}/documents", files={"file": ("x.txt", b"hello")})
    assert bad.status_code == 400
    empty_pdf = client.post(f"/api/projects/{pid}/documents", files={"file": ("vide.pdf", b"")})
    assert empty_pdf.status_code == 422 and "vide" in empty_pdf.json()["detail"]
    broken = client.post(f"/api/projects/{pid}/documents", files={"file": ("x.pdf", b"pas un pdf")})
    assert broken.status_code == 422 and "endommagé" in broken.json()["detail"]
    assert "Temp" not in broken.json()["detail"]  # aucun chemin interne n'est divulgué
    assert client.delete(f"/api/documents/{document_id}").status_code == 200
    assert client.get(f"/api/projects/{pid}/documents").json() == []
    assert not (pdf_dir / str(pid) / "rc.pdf").exists()

    # Supprimer un projet supprime ses documents et son dossier.
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})
    assert client.delete(f"/api/projects/{pid}").status_code == 200
    assert not (pdf_dir / str(pid)).exists()
    assert [p["id"] for p in client.get("/api/projects").json()] == [other]


@needs_db
def test_web_without_api_key_reports_clear_error(tmp_path):
    client, _ = web_client(tmp_path, with_fakes=False)
    assert "Plico" in client.get("/").text  # la page s'ouvre même sans clé
    pid = client.post("/api/projects", json={"name": "P"}).json()["id"]
    response = client.post(f"/api/projects/{pid}/search", json={"query": "caution"})
    assert response.status_code == 400
    assert "GEMINI_API_KEY" in response.json()["detail"]


class FakeModel:
    """Un modèle d'un fournisseur quelconque : renvoie un texte ou lève l'erreur prévue."""

    provider = "test"
    context_tokens = 100_000

    def __init__(self, name, outcome, calls):
        self.name, self.outcome, self.calls = name, outcome, calls

    def generate(self, system, prompt, schema=None):
        self.calls.append(self.name)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_generator_falls_back_and_skips_overloaded_primary(monkeypatch):
    from plico import retry
    from plico.providers.base import TemporaryError
    from plico.providers.chain import ModelChain

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
    calls = []
    chain = ModelChain([FakeModel("principal", TemporaryError("surchargé", "test"), calls),
                        FakeModel("secours", "Réponse [1]", calls)])
    assert chain.generate("système", "prompt") == "Réponse [1]"
    assert calls == ["principal", "secours"]
    # Question suivante : le principal vient d'échouer, on va directement au secours.
    chain.generate("système", "prompt")
    assert calls == ["principal", "secours", "secours"]
    assert chain.context_tokens == 100_000


def test_generator_reports_unavailable_when_all_models_fail(monkeypatch):
    from plico import retry
    from plico.answer import GenerationUnavailable
    from plico.providers.base import TemporaryError
    from plico.providers.chain import ModelChain

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
    calls = []
    down = TemporaryError("délai dépassé", "test")
    chain = ModelChain([FakeModel("principal", down, calls), FakeModel("secours", down, calls)])
    with pytest.raises(GenerationUnavailable):
        chain.generate("système", "prompt")
    assert calls == ["principal", "secours", "secours"]  # le dernier modèle a droit à 2 essais


def test_gemini_errors_are_translated_into_common_errors():
    import httpx2
    from google.genai import errors as genai_errors

    from plico.providers.base import AuthError, QuotaError, RequestError, TemporaryError
    from plico.providers.gemini import translate_error

    quota = translate_error(genai_errors.ClientError(429, {"error": {"message": "quota", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "59s"}]}}))
    assert isinstance(quota, QuotaError) and quota.retry_after == 59
    assert isinstance(translate_error(genai_errors.ServerError(503, {"error": {"message": "x"}})), TemporaryError)
    assert isinstance(translate_error(genai_errors.ClientError(
        400, {"error": {"message": "API key not valid."}})), AuthError)
    assert isinstance(translate_error(genai_errors.ClientError(404, {"error": {"message": "no"}})), RequestError)
    assert isinstance(translate_error(httpx2.ConnectTimeout("lent")), TemporaryError)
    bug = ZeroDivisionError()
    assert translate_error(bug) is bug


def test_openai_compatible_adapter_without_network():
    """Même adaptateur pour OpenAI, xAI, Mistral, Ollama… : testé avec un faux serveur."""
    import json

    import httpx

    from plico.providers.base import AuthError, QuotaError
    from plico.providers.openai_compat import OpenAICompatClient, OpenAICompatEmbedder, OpenAICompatModel

    requests = []

    def server(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.headers.get("authorization") == "Bearer mauvaise":
            return httpx.Response(401, json={"error": {"message": "invalid key"}})
        if request.url.path.endswith("/embeddings"):
            if body["model"] == "limite":
                return httpx.Response(429, headers={"retry-after": "120"}, json={"error": {"message": "rate"}})
            return httpx.Response(200, json={"data": [
                {"index": i, "embedding": [3.0, 4.0]} for i, _ in enumerate(body["input"])]})
        if body.get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": {"message": "json_schema is not supported"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '  {"objet": null} '}}]})

    transport = httpx.MockTransport(server)
    client = OpenAICompatClient("xai", "https://api.example/v1", "bonne", transport=transport)
    model = OpenAICompatModel(client, "modele-test")
    from plico.fiche import Fiche

    # Schéma strict refusé : l'adaptateur repasse en JSON simple avec le schéma dans les consignes.
    assert model.generate("consignes", "texte", schema=Fiche) == '{"objet": null}'
    assert requests[-1][1]["response_format"] == {"type": "json_object"}
    assert "schéma" in requests[-1][1]["messages"][0]["content"]
    assert model.context_tokens == 128_000

    embedder = OpenAICompatEmbedder(client, "emb", 2, send_dimensions=False)
    assert embedder.embed_queries(["a", "b"]) == [[0.6, 0.8], [0.6, 0.8]]  # normalisés
    assert embedder.name == "xai/emb"

    with pytest.raises(QuotaError) as error:  # 120 s > 90 s : quota du jour, pas de relance
        OpenAICompatEmbedder(client, "limite", 2).embed_query("a")
    assert error.value.retry_after == 120
    with pytest.raises(AuthError):
        OpenAICompatModel(OpenAICompatClient("xai", "https://api.example/v1", "mauvaise",
                                             transport=transport), "m").generate("s", "p")


def test_settings_choose_provider_from_env(monkeypatch):
    from plico.config import load_settings
    from plico.providers import make_generator

    for name in ["LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODEL", "LLM_API_KEY", "LLM_BASE_URL",
                 "GENERATION_MODEL", "GENERATION_FALLBACK_MODEL", "XAI_API_KEY"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("plico.config.load_dotenv", lambda: None)
    monkeypatch.setenv("LLM_PROVIDER", "xai")
    monkeypatch.setenv("LLM_MODEL", "grok-test")
    monkeypatch.setenv("XAI_API_KEY", "cle-xai")
    settings = load_settings()
    assert (settings.llm_base_url, settings.llm_api_key, settings.llm_fallback_model) == (
        "https://api.x.ai/v1", "cle-xai", "")
    chain = make_generator(settings)
    assert chain.description == "xai/grok-test"

    monkeypatch.setenv("LLM_PROVIDER", "inconnu")
    with pytest.raises(ValueError, match="inconnu"):
        load_settings()


# --- Vérification des chiffres et dates --------------------------------------

VERIFY_SOURCES = [
    SearchResult("rc.pdf", 2, "Article 5 : Caution provisoire",
                 "La caution provisoire est fixée à 25.000,00 dirhams, soit 1,5 % du montant.", 1.0),
    SearchResult("rc.pdf", 3, "Article 9 : Date limite",
                 "Les plis doivent être déposés avant le 15/12/2026 à 10h00.", 0.9),
    SearchResult("cps.pdf", 7, None,
                 "Le délai d'exécution est de trois mois. Pénalité : 125 000 dirhams.", 0.5),
]


def _statuses(answer):
    from plico.verify import verify_answer

    return [(c.text, c.status) for c in verify_answer(answer, VERIFY_SOURCES)]


def test_verify_accepts_equivalent_writings():
    answer = ("La caution est de 25 000 dirhams (1,5 %) [1]. Dépôt avant le 15 décembre 2026 "
              "à 10 heures [2]. Le délai est de 3 mois [3].")
    assert _statuses(answer) == [
        ("25 000", "ok"), ("1,5", "ok"), ("15 décembre 2026", "ok"), ("10 heures", "ok"), ("3", "ok"),
    ]


def test_verify_flags_altered_values_and_wrong_citations():
    answer = ("La date limite est le 16 décembre 2026 [2]. La pénalité est de 25 000 dirhams [3]. "
              "Le prix est de 12 000 dirhams. Le délai est de 3 mois.")
    assert _statuses(answer) == [
        ("16 décembre 2026", "missing"),  # date modifiée
        ("25 000", "other"),  # [3] contient 125 000, pas 25 000 : c'est [1] qui le contient
        ("12 000", "missing"),  # inventé
        ("3", "uncited"),  # juste, mais sans citation
    ]


def test_verify_ignores_citation_markers_and_reads_trailing_citation():
    assert _statuses("Caution de 25 000 dirhams. [1]") == [("25 000", "ok")]
    assert _statuses("Je ne trouve pas cette information [2].") == []


# --- Gestion des erreurs -----------------------------------------------------------

import psycopg
import pytesseract
from plico.providers.base import AuthError, QuotaError, RequestError, TemporaryError

from plico import pdf as pdf_module
from plico.errors import InvalidDocument, ServiceUnavailable, explain


def _image_page(document, text):
    """Ajoute une page « scannée » : le texte n'existe que sous forme d'image."""
    source = pymupdf.open()
    page = source.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 300), text, fontsize=24)
    target = document.new_page()
    target.insert_image(target.rect, pixmap=page.get_pixmap(dpi=100))


def test_scanned_pages_without_tesseract_are_reported_not_crashing(tmp_path, monkeypatch):
    def no_tesseract(_page):
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(pdf_module, "_ocr_page", no_tesseract)
    mixed = pymupdf.open()
    mixed.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 300), PAGES[1], fontsize=12)
    _image_page(mixed, "PAGE SCANNEE")
    mixed_path = tmp_path / "mixte.pdf"
    mixed.save(mixed_path)
    pages = read_pdf(mixed_path)
    assert [(p.ocr, p.unreadable) for p in pages] == [(False, False), (False, True)]
    assert "25 000" in pages[0].text  # la page lisible est gardée

    scanned = pymupdf.open()
    _image_page(scanned, "PAGE SCANNEE")
    scanned_path = tmp_path / "scan.pdf"
    scanned.save(scanned_path)
    # Erreur levée avant tout accès à la base : pas besoin de connexion.
    with pytest.raises(InvalidDocument, match="OCR"):
        ingest_pdf(None, scanned_path, HashEmbedder(), project_id=1)


def test_read_pdf_rejects_bad_files_with_clear_messages(tmp_path):
    empty = tmp_path / "vide.pdf"
    empty.write_bytes(b"")
    garbage = tmp_path / "faux.pdf"
    garbage.write_bytes(b"ceci n'est pas un pdf")
    protected = tmp_path / "protege.pdf"
    document = pymupdf.open()
    document.new_page().insert_text((72, 72), "secret")
    document.save(protected, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")

    for path, expected in [(empty, "vide"), (garbage, "endommagé"), (protected, "mot de passe"),
                           (tmp_path / "absent.pdf", "introuvable")]:
        with pytest.raises(InvalidDocument, match=expected):
            read_pdf(path)


def test_explain_translates_technical_errors():
    cases = [
        (QuotaError("quota", "xai", retry_after=30), 503, "quota. Attendez une minute"),
        (QuotaError("quota", "gemini", retry_after=25724), 503, "quota pour aujourd'hui"),
        (AuthError("refusée", "mistral"), 502, "clé API"),
        (TemporaryError("panne", "openai"), 503, "surchargé ou injoignable"),
        (RequestError("modèle inconnu", "ollama"), 502, "a refusé la requête"),
        (psycopg.OperationalError("refused"), 503, "base de données"),
    ]
    for error, status, words in cases:
        app_error = explain(error)
        assert app_error.status == status and words in str(app_error), error
    assert explain(ZeroDivisionError()) is None  # un bug reste un bug


class FailingGenerator:
    def __init__(self, error):
        self.error = error

    def generate(self, system, prompt):
        raise self.error


@needs_db
def test_web_turns_every_error_into_a_readable_message(sample_pdf, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from plico import web
    from plico.config import Settings

    def client_with(generator, database_url=os.environ["TEST_DATABASE_URL"]):
        settings = Settings(database_url, embedding_dim=DIM)
        app = web.create_app(settings, HashEmbedder(), generator, tmp_path / "pdfs", inline_jobs=True)
        client = TestClient(app, raise_server_exceptions=False)
        if database_url == os.environ["TEST_DATABASE_URL"]:  # base arrêtée : pas de connexion possible
            client.post("/api/auth/login", json={"email": TEST_EMAIL, "password": TEST_PASSWORD})
        return client

    with fresh_db() as connection:
        create_user(connection, TEST_EMAIL, TEST_PASSWORD)
    quota = client_with(FailingGenerator(QuotaError("q", "test", retry_after=20)))
    pid = quota.post("/api/projects", json={"name": "Erreurs"}).json()["id"]
    with sample_pdf.open("rb") as f:
        quota.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})

    question = {"query": "caution provisoire"}
    response = quota.post(f"/api/projects/{pid}/ask", json=question)
    assert response.status_code == 503 and "quota" in response.json()["detail"]

    # Un bug : message générique avec une référence, jamais la trace interne.
    bug = client_with(FailingGenerator(ZeroDivisionError("division par zéro")))
    response = bug.post(f"/api/projects/{pid}/ask", json=question)
    assert response.status_code == 500
    assert "référence" in response.json()["detail"] and "zéro" not in response.json()["detail"]

    # Validation traduite en français.
    response = quota.post("/api/projects", json={"name": "", "deadline": "pas une date"})
    assert response.status_code == 422
    assert response.json()["errors"] == ["Nom : ne peut pas être vide", "Date limite : date invalide"]

    # Fichier trop gros.
    monkeypatch.setattr(web, "MAX_UPLOAD_MB", 0)
    with sample_pdf.open("rb") as f:
        response = quota.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f)})
    assert response.status_code == 413

    # Base de données arrêtée.
    down = client_with(None, "postgresql://ao:ao@127.0.0.1:1/ao?connect_timeout=2")
    response = down.get("/api/projects")
    assert response.status_code == 503 and "base de données" in response.json()["detail"]


# --- Conversation ------------------------------------------------------------------

from plico.answer import GenerationUnavailable
from plico.conversation import CONDENSE_INSTRUCTION, condense_question, history_from_messages


class ChatGenerator:
    """Faux LLM qui distingue la reformulation de la rédaction de la réponse."""

    def __init__(self, rewrites, answers):
        self.rewrites, self.answers = list(rewrites), list(answers)
        self.calls = []  # (type d'appel, prompt)

    def generate(self, system, prompt):
        kind = "condense" if system == CONDENSE_INSTRUCTION else "answer"
        self.calls.append((kind, prompt))
        return (self.rewrites if kind == "condense" else self.answers).pop(0)


def test_condense_question_uses_history_and_has_safe_fallbacks():
    history = [("Quel est le montant de la caution provisoire du lot 1 ?",
                "La caution provisoire du lot 1 est de 25 000 dirhams [1].")]
    assert condense_question("Bonjour ?", [], ChatGenerator([], [])) == "Bonjour ?"  # pas d'appel

    generator = ChatGenerator(["« Quel est le montant de la caution provisoire du lot 2 ? »"], [])
    assert condense_question("Et pour le lot 2 ?", history, generator) == (
        "Quel est le montant de la caution provisoire du lot 2 ?")
    prompt = generator.calls[0][1]
    assert "caution provisoire du lot 1" in prompt and "[1]" not in prompt  # citations retirées

    class Down:
        def generate(self, system, prompt):
            raise GenerationUnavailable("indisponible")

    # Sans IA : la question précédente donne au moins le sujet à la recherche.
    assert condense_question("Et pour le lot 2 ?", history, Down()) == (
        "Quel est le montant de la caution provisoire du lot 1 ? Et pour le lot 2 ?")
    assert condense_question("Et ?", history, ChatGenerator([""], [])) == "Et ?"


def test_history_keeps_last_written_answers_only():
    messages = []
    for index in range(5):
        messages += [{"role": "user", "content": f"q{index}"},
                     {"role": "assistant", "content": f"r{index}",
                      "payload": {"mode": "search" if index == 4 else "ask"}}]
    assert history_from_messages(messages) == [("q1", "r1"), ("q2", "r2"), ("q3", "r3")]


@needs_db
def test_web_conversation_follow_up_question(sample_pdf, tmp_path):
    generator = ChatGenerator(
        rewrites=["Quelle est la date limite de dépôt des plis ?"],
        answers=["La caution provisoire est de 25 000 dirhams [1].",
                 "Les plis doivent être déposés avant le 15 décembre 2026 à 10 heures [1]."],
    )
    client, _ = web_client(tmp_path, generator)
    pid = client.post("/api/projects", json={"name": "Conversation"}).json()["id"]
    other = client.post("/api/projects", json={"name": "Autre"}).json()["id"]
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})

    first = client.post(f"/api/projects/{pid}/ask", json={"query": "Montant de la caution ?"}).json()
    cid = first["conversation_id"]
    assert first["standalone"] == "Montant de la caution ?"  # 1re question : pas de reformulation
    assert [kind for kind, _ in generator.calls] == ["answer"]

    second = client.post(f"/api/projects/{pid}/ask",
                         json={"query": "Et pour le dépôt ?", "conversation_id": cid}).json()
    assert second["conversation_id"] == cid
    assert second["standalone"] == "Quelle est la date limite de dépôt des plis ?"
    assert [kind for kind, _ in generator.calls] == ["answer", "condense", "answer"]
    assert "Montant de la caution ?" in generator.calls[1][1]  # l'historique est transmis
    # La recherche et la réponse utilisent la question reformulée.
    assert "Question : Quelle est la date limite de dépôt des plis ?" in generator.calls[2][1]
    assert second["sources"][0]["page"] == 3
    assert [(c["text"], c["status"]) for c in second["checks"]][0] == ("15 décembre 2026", "ok")

    listed = client.get(f"/api/projects/{pid}/conversations").json()
    assert [(c["id"], c["title"], c["question_count"]) for c in listed] == [
        (cid, "Montant de la caution ?", 2)]
    messages = client.get(f"/api/conversations/{cid}").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"] * 2
    assert messages[3]["payload"]["standalone"] == second["standalone"]

    # Recherche brute : enregistrée dans la conversation, sans appel au modèle.
    search = client.post(f"/api/projects/{pid}/search",
                         json={"query": "caution", "conversation_id": cid}).json()
    assert search["mode"] == "search" and len(generator.calls) == 3

    # Cloisonnement : la conversation d'un projet n'est pas utilisable depuis un autre.
    stolen = client.post(f"/api/projects/{other}/ask", json={"query": "x", "conversation_id": cid})
    assert stolen.status_code == 404
    # Une question qui échoue ne crée pas de conversation vide.
    assert client.get(f"/api/projects/{other}/conversations").json() == []

    assert client.delete(f"/api/conversations/{cid}").status_code == 200
    assert client.get(f"/api/conversations/{cid}").status_code == 404


# --- Fiche de synthèse -------------------------------------------------------------

import json as _json

from plico.errors import AppError
from plico.fiche import Fiche, build_fiche


class FicheGenerator:
    """Faux LLM : lit les sources numérotées du prompt et cite celles qui contiennent le texte."""

    def __init__(self, caution="25 000 dirhams", raw=None):
        self.caution, self.raw, self.calls = caution, raw, []

    def generate(self, system, prompt, schema=None):
        self.calls.append((prompt, schema))
        if self.raw is not None:
            return self.raw
        blocks = re.findall(r'<source id="(\d+)"[^>]*>\n(.*?)\n</source>', prompt, re.S)

        def cite(word):
            return [int(n) for n, text in blocks if word in text]

        return _json.dumps({
            "secteur": {"valeur": "public", "sources": cite("Objet")},
            "objet": {"valeur": "maintenance du parc informatique", "sources": cite("Objet")},
            "reference": {"valeur": "AO 12/2026", "sources": []},
            "caution_provisoire": {"valeur": self.caution, "sources": cite("Caution")},
            "date_limite": {"valeur": "15 décembre 2026 à 10 heures", "iso": "2026-12-15T10:00",
                            "sources": cite("Date limite")},
            # Date normalisée incohérente avec le texte : elle doit être écartée.
            "ouverture_plis": {"valeur": "15 décembre 2026", "iso": "2026-12-16T10:00",
                               "sources": cite("Date limite")},
            "pieces_exigees": [{"texte": "Caution provisoire de 25 000 dirhams", "sources": cite("Caution")}],
        })


@needs_db
def test_fiche_is_extracted_validated_and_verified(sample_pdf):
    with fresh_db() as connection:
        embedder = HashEmbedder()
        project = create_project(connection, name="Fiche")
        with pytest.raises(AppError, match="documents"):
            build_fiche(connection, project["id"], embedder, FicheGenerator())  # projet vide
        ingest_pdf(connection, sample_pdf, embedder, project["id"])

        generator = FicheGenerator()
        fiche = build_fiche(connection, project["id"], embedder, generator)
        prompt, schema = generator.calls[0]
        assert schema is Fiche  # le schéma est imposé au modèle
        assert all(text.split("\n")[1] in prompt for text in PAGES)  # les 3 pages ont été retrouvées
        fields = fiche["fields"]
        assert fields["caution_provisoire"]["status"] == "ok"
        assert fields["date_limite"]["status"] == "ok"
        assert fields["date_limite"]["iso"] == "2026-12-15T10:00"
        assert fields["ouverture_plis"]["iso"] is None  # 16 ≠ 15 : la date normalisée est rejetée
        assert fields["reference"]["status"] == "uncited"
        assert fields["objet"]["status"] == "cited"  # cité, mais rien de chiffré à vérifier
        assert fields["estimation"] is None and fields["lots"] == []
        assert fields["secteur"]["valeur"] == "public" and fields["contact"] is None
        assert fields["pieces_exigees"][0]["status"] == "ok"
        assert fiche["method"] == "integrale" and fiche["passages_read"] == 3
        assert [s["number"] for s in fiche["sources"]] == [1, 2, 3]  # seuls les passages cités

        # Fenêtre trop petite pour tout lire : retour à la recherche par champ.
        small = FicheGenerator()
        small.context_tokens = 1_000
        assert build_fiche(connection, project["id"], embedder, small)["method"] == "recherche"

        wrong = build_fiche(connection, project["id"], embedder, FicheGenerator("30 000 dirhams"))
        assert wrong["fields"]["caution_provisoire"]["status"] == "warn"

        with pytest.raises(AppError, match="mal formée") as error:
            build_fiche(connection, project["id"], embedder, FicheGenerator(raw='{"objet": 42}'))
        assert error.value.status == 502


@needs_db
def test_web_fiche_is_stored_and_marked_stale_when_documents_change(sample_pdf, tmp_path):
    client, _ = web_client(tmp_path, FicheGenerator())
    pid = client.post("/api/projects", json={"name": "Fiche web"}).json()["id"]
    assert client.get(f"/api/projects/{pid}/fiche").json()["fiche"] is None
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})

    created = client.post(f"/api/projects/{pid}/fiche")
    assert created.status_code == 202, created.text
    body = created.json()["result"]
    assert body["labels"]["public"]["date_limite"] == "Date limite de dépôt"
    assert body["labels"]["prive"]["date_limite"] == "Date limite de remise"
    assert body["fiche"]["fields"]["date_limite"]["iso"] == "2026-12-15T10:00"
    assert body["fiche"]["stale"] is False

    other = tmp_path / "avenant.pdf"
    document = pymupdf.open()
    document.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 300), "Avenant : report de la date.")
    document.save(other)
    with other.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("avenant.pdf", f, "application/pdf")})
    assert client.get(f"/api/projects/{pid}/fiche").json()["fiche"]["stale"] is True


@needs_db
def test_web_market_type_public_private_or_unknown(tmp_path):
    client, _ = web_client(tmp_path)
    meta = client.get("/api/meta").json()
    assert meta["market_types"] == {"public": "Marché public", "prive": "Marché privé"}
    project = client.post("/api/projects", json={"name": "Devis", "market_type": "prive"}).json()
    assert project["market_type"] == "prive"
    pid = project["id"]
    assert client.patch(f"/api/projects/{pid}", json={"market_type": "autre"}).status_code == 422
    # null = « à déterminer » : la fiche le remplira d'après les documents.
    assert client.patch(f"/api/projects/{pid}", json={"market_type": None}).json()["market_type"] is None
    assert client.post("/api/projects", json={"name": "Sans type"}).json()["market_type"] is None


def test_fiche_labels_follow_market_type():
    from plico.fiche import LABELS, fiche_as_text

    assert (LABELS["public"]["maitre_ouvrage"], LABELS["prive"]["maitre_ouvrage"]) == ("Maître d'ouvrage", "Client")
    fiche = {"fields": {"secteur": {"valeur": "prive", "sources": [1], "status": "cited"},
                        "maitre_ouvrage": {"valeur": "Atlas SARL", "sources": [1], "status": "cited"}}}
    text = fiche_as_text(fiche)  # type déduit de la fiche ; champs absents = « non trouvé »
    assert "Client : Atlas SARL [1]" in text and "Budget : non trouvé" in text
    assert "Maître d'ouvrage : Atlas SARL" in fiche_as_text(fiche, "public")


def test_retry_waits_the_delay_requested_by_the_server(monkeypatch):
    from plico import retry

    def quota(delay):
        return QuotaError("quota", "test", retry_after=delay)

    slept = []
    monkeypatch.setattr(retry.time, "sleep", slept.append)
    attempts = iter([quota(59), "ok"])

    def call():
        outcome = next(attempts)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    assert retry.with_retry(call) == "ok"
    assert slept == [60.0]  # quota par minute : on attend le délai indiqué (+1 s)

    def daily():
        raise quota(25724)  # quota de la journée : inutile d'attendre 7 heures

    with pytest.raises(QuotaError):
        retry.with_retry(daily)
    assert slept == [60.0]


@needs_db
def test_changing_embedding_model_requires_reindex(sample_pdf):
    from plico.db import IndexMismatch, check_index
    from plico.ingest import reindex

    class SmallEmbedder(HashEmbedder):
        """Un autre modèle d'embeddings, avec une autre dimension."""

        name, dimension = "test/petit", 64

        def embed_query(self, text):
            return normalize(HashEmbedder.embed_query(self, text)[:64])

    with fresh_db() as connection:
        project = create_project(connection, name="Index")
        ingest_pdf(connection, sample_pdf, HashEmbedder(), project["id"])
        check_index(connection, "test/hash", DIM)  # même modèle : accepté

        other = SmallEmbedder()
        with pytest.raises(IndexMismatch, match="reindex"):
            check_index(connection, other.name, other.dimension)
        with pytest.raises(IndexMismatch):  # pas d'import avec un autre modèle non plus
            ingest_pdf(connection, sample_pdf, other, project["id"])

        assert reindex(connection, other) == 3
        check_index(connection, other.name, other.dimension)  # le nouveau modèle est accepté
        query = "Quel est le montant de la caution provisoire ?"
        results = hybrid_search(connection, query, other.embed_query(query), project_id=project["id"])
        assert results[0].page == 2


# --- Adaptateur Anthropic (Claude) : vrai SDK, faux serveur --------------------------

def _anthropic_with_fake_server(replies):
    """Client Anthropic réel dont les requêtes partent vers un faux serveur local."""
    import json

    import anthropic
    import httpx2

    requests = []

    def server(request):
        body = json.loads(request.content) if request.content else {}
        requests.append((request.url.path, dict(request.headers), body))
        status, payload, headers = replies.pop(0)
        return httpx2.Response(status, json=payload, headers=headers)

    client = anthropic.Anthropic(api_key="cle-test", max_retries=0,
                                 http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(server)))
    return client, requests


def _message(text, stop_reason="end_turn"):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": text}],
            "stop_reason": stop_reason, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}


def test_anthropic_adapter_sends_documented_requests():
    from plico.fiche import Fiche
    from plico.providers.claude import REFUSAL_FALLBACK_BETA, AnthropicModel

    client, requests = _anthropic_with_fake_server([
        (200, _message("La caution est de 25 000 dirhams [1]."), {}),
        (200, _message('{"objet": {"valeur": "Climatisation", "sources": [1]}}'), {}),
        (200, {"id": "claude-opus-5-5", "type": "model", "display_name": "Claude Opus 5.5",
               "created_at": "2026-01-01T00:00:00Z", "max_input_tokens": 1_000_000, "max_tokens": 128_000}, {}),
    ])
    model = AnthropicModel("claude-opus-5-5", client=client)

    # Réponse libre : texte seul (bloc de raisonnement ignoré), repli serveur en cas de refus.
    assert model.generate("consignes", "question") == "La caution est de 25 000 dirhams [1]."
    _path, headers, body = requests[0]
    assert REFUSAL_FALLBACK_BETA in headers.get("anthropic-beta", "")
    assert body["fallbacks"] == "default" and body["system"] == "consignes"
    assert body["output_config"] == {"effort": "medium"} and "temperature" not in body

    # Sortie structurée : schéma envoyé par le SDK, JSON renvoyé tel quel puis validé par Plico.
    assert Fiche.model_validate_json(model.generate("consignes", "dossier", schema=Fiche)).objet.valeur == "Climatisation"
    structured = requests[1][2]["output_config"]["format"]
    assert structured["type"] == "json_schema" and "objet" in structured["schema"]["properties"]

    assert model.context_tokens == 1_000_000  # demandé une fois à l'API des modèles
    assert requests[2][0].endswith("/models/claude-opus-5-5")


def test_anthropic_adapter_translates_errors_and_refusals():
    from plico.providers.base import AuthError, QuotaError, RequestError, TemporaryError
    from plico.providers.claude import AnthropicModel

    error = lambda kind, message: {"type": "error", "error": {"type": kind, "message": message}}  # noqa: E731
    client, requests = _anthropic_with_fake_server([
        (429, error("rate_limit_error", "trop de requêtes"), {"retry-after": "30"}),
        (529, error("overloaded_error", "surchargé"), {}),
        (401, error("authentication_error", "clé invalide"), {}),
        (404, error("not_found_error", "modèle inconnu"), {}),
        (200, _message("", stop_reason="refusal"), {}),
    ])
    model = AnthropicModel("claude-haiku-5-5", client=client)  # sans repli serveur : endpoint standard
    with pytest.raises(QuotaError) as quota:
        model.generate("s", "p")
    assert quota.value.retry_after == 30
    assert "anthropic-beta" not in requests[0][1] and "fallbacks" not in requests[0][2]
    with pytest.raises(TemporaryError):  # 529 : réessayer, ou passer au modèle de secours
        model.generate("s", "p")
    with pytest.raises(AuthError):
        model.generate("s", "p")
    with pytest.raises(RequestError, match="404"):
        model.generate("s", "p")
    with pytest.raises(RequestError, match="refusé"):
        model.generate("s", "p")


def test_anthropic_provider_settings(monkeypatch):
    from plico.config import load_settings
    from plico.providers import make_embedder, make_generator

    for name in ["LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODEL", "LLM_API_KEY", "GENERATION_MODEL",
                 "GENERATION_FALLBACK_MODEL", "EMBEDDING_PROVIDER", "EMBEDDING_MODEL"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("plico.config.load_dotenv", lambda: None)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "cle-test")
    settings = load_settings()
    assert settings.llm_model == "claude-opus-5-5" and settings.llm_fallback_model == ""
    assert make_generator(settings).description == "anthropic/claude-opus-5-5"

    monkeypatch.setenv("EMBEDDING_PROVIDER", "anthropic")
    with pytest.raises(ValueError, match="embeddings"):
        make_embedder(load_settings())
