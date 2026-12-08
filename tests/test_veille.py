"""Veille : collecte polie, lecture des sources, vérification, tri par compte, API."""
import json
import os
from datetime import date, datetime, timedelta

import httpx
import pymupdf
import pytest
from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db

from plico import accounts, actions, veille
from plico.db import connect

PASSWORD = "mot-de-passe-solide"
TODAY = date(2026, 12, 1)


def _fetcher(routes: dict, seen: list | None = None) -> veille.Fetcher:
    """Faux web : adresse (sans paramètres) -> (code, contenu)."""
    def handler(request):
        if seen is not None:
            seen.append(request)
        key = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        status, body = routes.get(key, (404, ""))
        content = body if isinstance(body, bytes) else (json.dumps(body) if isinstance(body, dict) else body).encode()
        return httpx.Response(status, content=content)
    return veille.Fetcher(httpx.MockTransport(handler), delay=0)


# --- Collecte polie ------------------------------------------------------------------------

def test_fetcher_respects_robots_txt_and_says_who_it_is():
    seen = []
    fetcher = _fetcher({"https://ouvert.test/robots.txt": (200, "User-agent: *\nDisallow: /prive/"),
                        "https://ouvert.test/avis": (200, "ok"), "https://panne.test/robots.txt": (500, "")}, seen)
    assert fetcher.get("https://ouvert.test/avis").text == "ok"
    with pytest.raises(veille.SourceBlocked):
        fetcher.get("https://ouvert.test/prive/liste")
    with pytest.raises(veille.SourceBlocked):  # site en panne : on ne lit rien, par prudence
        fetcher.get("https://panne.test/avis")
    assert fetcher.allowed("https://sans-robots.test/avis")  # pas de robots.txt (404) : permis
    assert all(r.headers["user-agent"].startswith("Plico/") for r in seen)
    assert sum(r.url.path == "/robots.txt" for r in seen if r.url.host == "ouvert.test") == 1  # lu une fois


# --- Banque mondiale --------------------------------------------------------------------------

def _bank_row(id_, day, kind="Invitation for Bids", country="Morocco", status="Published"):
    return {"id": id_, "notice_type": kind, "noticedate": day, "notice_status": status,
            "submission_deadline_date": "2026-12-20T00:00:00Z", "submission_deadline_time": "10:30",
            "project_ctry_name": country, "project_name": "Programme numérique", "bid_reference_no": "MA-IT-01",
            "bid_description": "Fourniture de matériel informatique", "contact_organization": "Ministère",
            "notice_text": "<p>Fourniture &amp; installation de <b>serveurs</b></p>"}


def test_world_bank_notices_are_read_since_the_last_run():
    seen = []
    api = {"procnotices": [_bank_row("OP1", "30-Nov-2026"), _bank_row("OP2", "29-Nov-2026", kind="Contract Award"),
                           _bank_row("OP3", "28-Nov-2026", country="Senegal"), _bank_row("OP4", "20-Nov-2026")]}
    fetcher = _fetcher({"https://search.worldbank.org/robots.txt": (404, ""),
                        "https://search.worldbank.org/api/v2/procnotices": (200, api)}, seen)
    notices, cursor = veille.WorldBankSource().fetch(fetcher, "2026-11-25", TODAY)
    assert [n["external_id"] for n in notices] == ["OP1", "OP3"]  # attribution ignorée, OP4 trop ancien
    assert cursor == "2026-11-30"
    first = notices[0]
    assert first["country"] == "Maroc" and notices[1]["country"] == "Sénégal"
    assert first["deadline"] == datetime.fromisoformat("2026-12-20T10:30:00+00:00")
    assert first["url"].endswith("/procurement-detail/OP1")
    assert "Fourniture & installation de serveurs" in first["summary"]
    query = seen[-1].url.params
    assert "Morocco" in query["project_ctry_name_exact"] and "Cote d'Ivoire" in query["project_ctry_name_exact"]


# --- Quotidien des marchés publics du Burkina -------------------------------------------------

def _bulletin() -> bytes:
    document = pymupdf.open()
    texts = ["Quotidien des marchés publics n°4514 : Résultats provisoires\nDemande de prix n°2026-001/ANCIEN attribuée.",
             "AVIS DE DEMANDE DE PRIX\nN°2026-00019/MESFPT/SG/DMP\nAcquisition de matériels informatiques.\n"
             "Date limite de dépôt : 15 décembre 2026 à 9 heures."]
    for text in texts:
        document.new_page().insert_textbox(pymupdf.Rect(40, 40, 560, 800), text, fontsize=11)
    return document.tobytes()


class BulletinReader:
    """Faux modèle : un avis exact, un avis à la référence inventée, un avis hors des pages."""

    def __init__(self):
        self.prompts = []

    def generate(self, system, prompt, schema=None):
        self.prompts.append(prompt)
        return json.dumps({"avis": [
            {"page": 2, "type": "Demande de prix", "reference": "N°2026-00019/MESFPT/SG/DMP",
             "objet": "Acquisition de matériels informatiques", "acheteur": "MESFPT",
             "date_limite": "15 décembre 2026 à 9 heures", "date_limite_iso": "2026-12-15T09:00", "resume": "Lot unique."},
            {"page": 2, "type": "Appel d'offres", "reference": "N°9999-INVENTE", "objet": "Avis imaginaire",
             "resume": "?"},
            {"page": 9, "type": "Appel d'offres", "reference": "N°1", "objet": "Page inexistante", "resume": "?"},
        ]})


def test_burkina_bulletin_is_read_by_the_model_and_checked_against_its_pages():
    listing = ('<a href="http://dgcmef.gov.bf/sites/default/files/2026-10/Quotidien%20n%C2%B04513.pdf">4513</a>'
               '<a href="/sites/default/files/2026-10/Quotidien%20N%C2%B04514.pdf">4514</a>')
    reader = BulletinReader()
    fetcher = _fetcher({"https://dgcmef.gov.bf/robots.txt": (200, "User-agent: *\nDisallow: /admin/"),
                        "https://dgcmef.gov.bf/fr/node": (200, listing),
                        "https://dgcmef.gov.bf/sites/default/files/2026-10/Quotidien N°4514.pdf": (200, _bulletin())})
    source = veille.DgcmefSource(reader)
    assert sorted(source.issues(fetcher)) == [4513, 4514]
    notices, cursor = source.fetch(fetcher, None, TODAY)  # premier passage : le dernier numéro seulement
    assert cursor == "4514" and "=== Page 2 ===" in reader.prompts[0]
    assert [(n["reference"], n["verified"]) for n in notices] == [
        ("N°2026-00019/MESFPT/SG/DMP", True), ("N°9999-INVENTE", False)]  # inventé : signalé, page 9 : écarté
    exact = notices[0]
    assert exact["deadline"].astimezone().strftime("%d/%m/%Y %H:%M") == "15/12/2026 09:00"
    assert exact["url"].endswith("Quotidien%20N%C2%B04514.pdf#page=2") and exact["country"] == "Burkina Faso"
    assert source.fetch(fetcher, "4514", TODAY) == ([], "4514")  # rien de neuf


# --- Collecte, tri, API ------------------------------------------------------------------------

class FakeSource:
    def __init__(self, name, notices=(), error=None):
        self.name, self.notices, self.error = name, list(notices), error

    def fetch(self, fetcher, cursor, today):
        if self.error:
            raise self.error
        return self.notices, "c1"


def _notice(external_id, title, country="Burkina Faso", days=10):
    return {"external_id": external_id, "title": title, "buyer": "Ministère", "country": country,
            "notice_type": "Appel d'offres", "reference": external_id, "published_on": TODAY,
            "deadline": datetime.now().astimezone() + timedelta(days=days), "url": f"https://avis.test/{external_id}",
            "page": None, "verified": True, "summary": f"{title}. Fourniture et maintenance."}


class Scorer:
    """Faux modèle de tri : 85 si l'avis parle d'informatique, 10 sinon."""

    def __init__(self):
        self.calls = 0

    def generate(self, system, prompt, schema=None):
        self.calls += 1
        import re

        notes = []
        for id_, body in re.findall(r'<avis id="(\d+)">\n(.*?)\n</avis>', prompt, flags=re.S):
            it = "informatique" in body
            notes.append({"id": int(id_), "score": 85 if it else 10, "raisons": ["Cœur de métier"] if it else [],
                          "points_bloquants": [] if it else ["Hors sujet"]})
        return json.dumps({"notes": notes})


@needs_db
def test_collect_keeps_going_when_a_source_fails_and_never_stores_twice():
    with fresh_db() as connection:
        good = FakeSource("banque_mondiale", [_notice("A1", "Maintenance informatique"), _notice("A2", "Routes")])
        broken = FakeSource("dgcmef_bf", error=httpx.ConnectError("injoignable"))
        assert veille.collect(connection, [good, broken], None, HashEmbedder()) == {"banque_mondiale": 2, "dgcmef_bf": 0}
        assert veille.collect(connection, [good], None, HashEmbedder()) == {"banque_mondiale": 0}
        status = {s["source"]: s for s in veille.source_status(connection)}
        assert status["dgcmef_bf"]["last_error"] == "injoignable" and status["banque_mondiale"]["cursor"] == "c1"
        assert connection.execute("SELECT count(*) FROM notices WHERE embedding IS NOT NULL").fetchone()[0] == 2
        assert veille.claim_daily_run(connection) and not veille.claim_daily_run(connection)  # une fois par jour


@needs_db
def test_matching_filters_then_scores_only_new_open_notices_for_each_company():
    with fresh_db() as connection:
        user = accounts.create_user(connection, "it@plico.local", PASSWORD)
        veille.collect(connection, [FakeSource("banque_mondiale", [
            _notice("B1", "Maintenance informatique des écoles"), _notice("B2", "Construction de routes"),
            _notice("B3", "Matériel informatique", country="Maroc"), _notice("B4", "Informatique close", days=-2)])],
            None, HashEmbedder())
        actions.save_profile(connection, user["id"], name="Atlas", description="Maintenance informatique et réseaux")
        scorer = Scorer()
        assert veille.match_user(connection, user["id"], actions.get_profile(connection, user["id"]),
                                 HashEmbedder(), scorer) == 0  # veille non activée
        actions.save_watch(connection, user["id"], True, ["Burkina Faso"], "informatique")
        profile = actions.get_profile(connection, user["id"])
        assert veille.match_user(connection, user["id"], profile, HashEmbedder(), scorer) == 2  # B1, B2 seulement
        found = veille.matches(connection, user["id"])
        assert [(m["reference"], m["score"]) for m in found] == [("B1", 85), ("B2", 10)]
        assert found[0]["reasons"] == ["Cœur de métier"] and found[1]["blockers"] == ["Hors sujet"]
        calls = scorer.calls
        assert veille.match_user(connection, user["id"], profile, HashEmbedder(), scorer) == 0  # déjà notés
        assert scorer.calls == calls


@needs_db
def test_watch_api_settings_refresh_and_isolation(tmp_path):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    with fresh_db() as connection:
        accounts.create_user(connection, "a@plico.local", PASSWORD)
        accounts.create_user(connection, "b@plico.local", PASSWORD)
    scorer = Scorer()
    app = create_app(Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001",
                              embedding_dim=DIM), HashEmbedder(), scorer, tmp_path / "pdfs", inline_jobs=True)
    app.state.worker.sources_factory = lambda generator: [
        FakeSource("banque_mondiale", [_notice("C1", "Maintenance informatique")])]
    app.state.worker.fetcher_factory = lambda: None
    alice, bob = TestClient(app), TestClient(app)
    for client, email in ((alice, "a@plico.local"), (bob, "b@plico.local")):
        assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200

    assert alice.post("/api/veille/refresh").status_code == 422  # veille pas encore activée
    assert alice.put("/api/veille/settings", json={"enabled": True, "countries": ["Atlantide"]}).status_code == 422
    alice.put("/api/profile", json={"name": "Atlas", "description": "Maintenance informatique"})
    saved = alice.put("/api/veille/settings", json={"enabled": True, "countries": ["Burkina Faso"], "keywords": " réseaux "})
    assert saved.json() == {"enabled": True, "countries": ["Burkina Faso"], "keywords": "réseaux", "email": True}

    job = alice.post("/api/veille/refresh").json()
    assert job["status"] == "done" and job["result"]["scored"] == 1
    page = alice.get("/api/veille").json()
    assert [m["reference"] for m in page["matches"]] == ["C1"] and page["has_profile"]
    assert "Maroc" in page["countries"] and page["sources"][0]["label"] == "Banque mondiale"
    assert bob.get("/api/veille").json()["matches"] == []  # le tri d'Alice n'est qu'à elle
    notice_id = page["matches"][0]["id"]
    assert bob.post(f"/api/veille/{notice_id}/dismiss").status_code == 404
    assert alice.post(f"/api/veille/{notice_id}/dismiss").status_code == 200
    assert alice.get("/api/veille").json()["matches"] == []
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert connection.execute("SELECT count(*) FROM notices").fetchone()[0] == 1  # l'avis reste, commun


# --- 6b : e-mail du matin, « Créer le projet » -----------------------------------------------

def test_digest_lists_score_deadline_reason_and_risk():
    items = [{"id": 1, "title": "Maintenance informatique", "buyer": "Ministère", "country": "Maroc",
              "deadline": datetime(2026, 12, 20, 10).astimezone(), "url": "https://avis.test/1", "score": 85,
              "reasons": ["Cœur de métier"], "blockers": ["3 références exigées"]}]
    subject, body = veille.digest(items, "https://plico.exemple")
    assert subject == "Plico : 1 appel d'offres pour vous ce matin"
    assert "[85/100] Maintenance informatique" in body and "date limite 20/12/2026" in body
    assert "+ Cœur de métier" in body and "! 3 références exigées" in body
    assert "https://plico.exemple/#/veille" in body


def _wb_api(notice_id="W1"):
    return {"procnotices": [{"id": notice_id, "notice_text": "<p>Premier paragraphe : fourniture.</p>" + "<p>Clause, longue.</p>" * 300 + "<p>Second : "
                             "date limite le 20 décembre 2026.</p>"}]}


def test_notice_documents_come_from_the_official_text():
    fetcher = _fetcher({"https://search.worldbank.org/robots.txt": (404, ""),
                        "https://search.worldbank.org/api/v2/procnotices": (200, _wb_api()),
                        "https://dgcmef.gov.bf/robots.txt": (404, ""),
                        "https://dgcmef.gov.bf/q.pdf": (200, _bulletin())})
    bank = {"id": 1, "source": "banque_mondiale", "external_id": "W1", "title": "Fourniture de serveurs",
            "buyer": "Ministère", "country": "Maroc", "notice_type": "Invitation for Bids", "reference": "MA/IT 01",
            "deadline": None, "url": "https://avis.test/W1", "page": None, "summary": "court"}
    name, content = veille.notice_document(fetcher, bank)
    with pymupdf.open(stream=content, filetype="pdf") as document:
        text = "".join(page.get_text() for page in document)
    assert name == "Avis-MA-IT-01.pdf" and "Premier paragraphe" in text and "Second" in text and "Maroc" in text
    assert text.count("Clause, longue.") == 300  # un long avis coule sur plusieurs pages, rien de perdu
    burkina = {**bank, "source": "dgcmef_bf", "page": 2, "url": "https://dgcmef.gov.bf/q.pdf#page=2"}
    _name, content = veille.notice_document(fetcher, burkina)
    with pymupdf.open(stream=content, filetype="pdf") as document:
        assert document.page_count == 1 and "MESFPT" in document[0].get_text()  # page 2 (la dernière)


def _watch_app(tmp_path, scorer, fetcher_routes=None):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    app = create_app(Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001",
                              embedding_dim=DIM), HashEmbedder(), scorer, tmp_path / "pdfs", inline_jobs=True)
    app.state.worker.sources_factory = lambda generator: [FakeSource("banque_mondiale", [
        {**_notice("W1", "Maintenance informatique"), "reference": "MA-IT-01"}])]
    app.state.worker.fetcher_factory = lambda: _fetcher(fetcher_routes or {
        "https://search.worldbank.org/robots.txt": (404, ""),
        "https://search.worldbank.org/api/v2/procnotices": (200, _wb_api())})
    return app, TestClient


@needs_db
def test_morning_email_sends_each_good_notice_once(tmp_path, monkeypatch):
    from plico import mail

    sent = []
    monkeypatch.setattr(mail, "send_mail", lambda settings, to, subject, body: sent.append((to, subject, body)))
    with fresh_db() as connection:
        user = accounts.create_user(connection, "matin@plico.local", PASSWORD)
        actions.save_profile(connection, user["id"], name="Atlas", description="Maintenance informatique")
        actions.save_watch(connection, user["id"], True, [], None)
    app, _client = _watch_app(tmp_path, Scorer())
    worker = app.state.worker
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert worker.run_veille(connection, user["id"])["mailed"] == 0  # à la demande : pas d'e-mail
        assert worker.run_veille(connection)["mailed"] == 1  # veille du matin : l'avis noté 85
        assert worker.run_veille(connection)["mailed"] == 0  # déjà envoyé
    assert [(to, subject) for to, subject, _ in sent] == [("matin@plico.local", "Plico : 1 appel d'offres pour vous ce matin")]


@needs_db
def test_morning_run_calls_no_model_when_nobody_watches(tmp_path):
    """Sans compte qui a activé la veille (avec un profil rempli), la collecte n'a pas lieu."""
    with fresh_db() as connection:
        user = accounts.create_user(connection, "vide@plico.local", PASSWORD)
        actions.save_watch(connection, user["id"], True, [], None)  # activée, mais profil vide
    app, _client = _watch_app(tmp_path, Scorer())
    worker = app.state.worker
    worker.sources_factory = lambda generator: pytest.fail("aucune source ne doit être lue")
    worker.embedder_factory = lambda: pytest.fail("aucun vecteur ne doit être calculé")
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert worker.run_veille(connection) == {"added": {}, "scored": 0, "mailed": 0}
        assert connection.execute("SELECT count(*) FROM notices").fetchone()[0] == 0


@needs_db
def test_create_project_from_a_notice(tmp_path):
    with fresh_db() as connection:
        for email in ("p@plico.local", "q@plico.local"):
            user = accounts.create_user(connection, email, PASSWORD)
            actions.save_profile(connection, user["id"], name="Atlas", description="Maintenance informatique")
            actions.save_watch(connection, user["id"], True, [], None)
    app, client_class = _watch_app(tmp_path, Scorer())
    paul, quinn = client_class(app), client_class(app)
    for client, email in ((paul, "p@plico.local"), (quinn, "q@plico.local")):
        assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    assert paul.post("/api/veille/refresh").json()["status"] == "done"
    notice_id = paul.get("/api/veille").json()["matches"][0]["id"]

    assert quinn.post(f"/api/veille/{notice_id}/project").status_code == 404  # pas dans SES avis
    created = paul.post(f"/api/veille/{notice_id}/project").json()
    project = created["project"]
    assert project["name"] == "Maintenance informatique" and project["reference"] == "MA-IT-01"
    assert project["organization"] == "Ministère" and project["deadline"] and project["market_type"] == "public"
    assert created["job"]["status"] == "done" and created["job"]["result"]["filename"] == "Avis-MA-IT-01.pdf"
    documents = paul.get(f"/api/projects/{project['id']}/documents").json()
    assert [d["filename"] for d in documents] == ["Avis-MA-IT-01.pdf"]
    tasks = paul.get(f"/api/projects/{project['id']}/tasks").json()
    assert [(t["kind"], t["label"]) for t in tasks] == [
        ("echeance", "Date limite de dépôt des offres"),
        ("tache", "Obtenir le dossier d'appel d'offres complet (DAO) auprès de Ministère")]
    assert paul.get("/api/veille").json()["matches"][0]["project_id"] == project["id"]
    again = paul.post(f"/api/veille/{notice_id}/project").json()
    assert again["existing"] and again["project"]["id"] == project["id"]  # ouvert, pas recréé
    assert len(paul.get("/api/projects").json()) == 1
