"""Production : file de tâches, rappels par e-mail, clé d'IA personnelle, santé et en-têtes."""
import os
from datetime import datetime, timedelta

import pytest
from test_agent import AssistantTurn, ScriptedModel
from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db, sample_pdf  # noqa: F401 (fixture)

from plico import accounts, actions, jobs, keys, mail, reminders
from plico.config import Settings
from plico.db import connect, create_project
from plico.providers.base import AuthError, TemporaryError
from plico.storage import LocalStorage

PASSWORD = "mot-de-passe-solide"


def _settings(**overrides) -> Settings:
    return Settings(os.environ.get("TEST_DATABASE_URL", "postgresql://x/x"), embedding_model="gemini-embedding-001",
                    embedding_dim=DIM, **overrides)


def _client(tmp_path, generator=None, inline=False, **overrides):
    from fastapi.testclient import TestClient

    from plico.web import create_app

    app = create_app(_settings(**overrides), HashEmbedder(), generator, tmp_path / "pdfs", inline_jobs=inline)
    return app, TestClient


def _login(app, client_class, email):
    client = client_class(app)
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    return client


# --- File de tâches ------------------------------------------------------------------------

class _Worker(jobs.Worker):
    """Worker dont le traitement « fiche » est remplacé par un scénario (succès, panne, bug)."""

    def __init__(self, outcomes, pdf_dir):
        super().__init__(_settings(), LocalStorage(pdf_dir), HashEmbedder, None)
        self.outcomes = list(outcomes)

    def _fiche(self, connection, job):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@needs_db
def test_queue_hands_each_job_to_one_worker_and_retries_passing_failures(tmp_path):
    with fresh_db() as connection:
        user = accounts.create_user(connection, "q@plico.local", PASSWORD)
        project = create_project(connection, name="File", owner_id=user["id"])
        first = jobs.enqueue(connection, user["id"], project["id"], "fiche", {})
        second = jobs.enqueue(connection, user["id"], project["id"], "fiche", {})

        # Deux workers en même temps : chacun prend une tâche différente (FOR UPDATE SKIP LOCKED).
        with connect(os.environ["TEST_DATABASE_URL"]) as other:
            taken = [jobs.claim(connection)["id"], jobs.claim(other)["id"]]
            assert sorted(taken) == [first["id"], second["id"]] and jobs.claim(other) is None
        # Un worker mort au milieu : sa tâche est reprise une fois le verrou expiré.
        connection.execute("UPDATE jobs SET locked_until = now() - interval '1 minute' WHERE id = %s", (first["id"],))
        connection.commit()
        assert jobs.claim(connection)["id"] == first["id"]
        connection.execute("UPDATE jobs SET status = 'queued', attempts = 0, locked_until = NULL")
        connection.commit()

        worker = _Worker([TemporaryError("surchargé", "test"), {"ok": True}], tmp_path)
        assert worker.run_once(connection, first["id"])
        retried = jobs.get_job(connection, first["id"])
        assert retried["status"] == "queued" and "Nouvel essai dans une minute" in retried["error"]
        assert jobs.claim(connection, first["id"]) is None  # pas avant le délai
        connection.execute("UPDATE jobs SET run_after = now() WHERE id = %s", (first["id"],))
        connection.commit()
        assert worker.run_once(connection, first["id"])
        done = jobs.get_job(connection, first["id"])
        assert done["status"] == "done" and done["result"] == {"ok": True} and done["attempts"] == 2

        # Un bug : échec définitif, message générique avec une référence, jamais la trace.
        worker = _Worker([ZeroDivisionError("secret interne")], tmp_path)
        worker.run_once(connection, second["id"])
        failed = jobs.get_job(connection, second["id"])
        assert failed["status"] == "failed" and "référence" in failed["error"] and "secret" not in failed["error"]


@needs_db
def test_upload_is_checked_at_once_then_indexed_by_the_worker(sample_pdf, tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "f@plico.local", PASSWORD)
        accounts.create_user(connection, "g@plico.local", PASSWORD)
    app, client_class = _client(tmp_path)  # sans exécution dans la requête : comme en production
    frank, gina = _login(app, client_class, "f@plico.local"), _login(app, client_class, "g@plico.local")
    pid = frank.post("/api/projects", json={"name": "Arrière-plan"}).json()["id"]

    # Ce qui se voit vite est refusé tout de suite, sans tâche ni fichier laissé derrière.
    assert frank.post(f"/api/projects/{pid}/documents", files={"file": ("x.pdf", b"pas un pdf")}).status_code == 422
    assert frank.post(f"/api/projects/{pid}/documents", files={"file": ("v.pdf", b"")}).status_code == 422
    incoming = tmp_path / "pdfs" / str(pid) / ".incoming"
    assert not incoming.exists() or not any(incoming.iterdir())

    with sample_pdf.open("rb") as f:
        response = frank.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})
    job = response.json()
    assert response.status_code == 202 and job["status"] == "queued"
    assert frank.get(f"/api/projects/{pid}/documents").json() == []  # pas encore indexé
    assert gina.get(f"/api/jobs/{job['id']}").status_code == 404  # la tâche d'un autre compte

    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert app.state.worker.run_once(connection)
    finished = frank.get(f"/api/jobs/{job['id']}").json()
    assert finished["status"] == "done" and finished["result"]["pages"] == 3
    assert [d["filename"] for d in frank.get(f"/api/projects/{pid}/documents").json()] == ["rc.pdf"]
    assert (tmp_path / "pdfs" / str(pid) / "rc.pdf").is_file()
    assert frank.get("/api/me").json()["usage"]["pages"] == 3  # compté une fois indexé


@needs_db
def test_an_unreadable_pdf_fails_for_good_and_its_file_is_removed(tmp_path):
    with fresh_db() as connection:
        user = accounts.create_user(connection, "h@plico.local", PASSWORD)
        project = create_project(connection, name="Illisible", owner_id=user["id"])
        storage = LocalStorage(tmp_path)
        staged = jobs.stage_key(project["id"], "scan.pdf")
        storage.write(staged, b"%PDF-1.4 abime")
        job = jobs.enqueue(connection, user["id"], project["id"], "import", {"staged": staged, "filename": "scan.pdf"})
        jobs.Worker(_settings(), storage, HashEmbedder, None).run_once(connection, job["id"])
        failed = jobs.get_job(connection, job["id"])
    assert failed["status"] == "failed" and "PDF" in failed["error"] and failed["attempts"] == 1
    assert not storage.path(staged).parent.exists()


# --- Rappels par e-mail ----------------------------------------------------------------------

def test_reminder_digest_groups_late_today_and_soon():
    now = datetime(2026, 12, 14, 9, 0).astimezone()
    items = [{"label": "Visite", "kind": "echeance", "due_at": now - timedelta(days=2), "project_id": 1,
              "project_name": "Témara"},
             {"label": "Dépôt des plis", "kind": "echeance", "due_at": now + timedelta(hours=1), "project_id": 1,
              "project_name": "Témara"},
             {"label": "Attestation", "kind": "piece", "due_at": now + timedelta(days=2), "project_id": 2,
              "project_name": "Rabat"}]
    subject, body = reminders.digest(items, now, "https://plico.exemple")
    assert subject == "Plico : 3 échéances à suivre dont 1 en retard"
    assert body.index("En retard") < body.index("Aujourd'hui") < body.index("Dans les 3 prochains jours")
    assert "14/12/2026 à 10:00 · Dépôt des plis (échéance) · Témara" in body
    assert "https://plico.exemple/#/p/2/suivi" in body


@needs_db
def test_reminders_are_sent_once_a_day_to_whoever_wants_them(monkeypatch):
    sent = []

    class FakeSMTP:  # serveur d'e-mails simulé
        def __init__(self, host, port, timeout):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            sent.append("tls")

        def login(self, user, password):
            sent.append(("login", user))

        def send_message(self, message):
            sent.append((message["To"], message["Subject"]))

    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    settings = _settings(smtp_host="smtp.exemple", smtp_user="plico", smtp_password="x", reminder_hour=8)
    with fresh_db() as connection:
        alice = accounts.create_user(connection, "alice@plico.local", PASSWORD)
        quiet = accounts.create_user(connection, "quiet@plico.local", PASSWORD)
        connection.execute("UPDATE users SET email_reminders = false WHERE id = %s", (quiet["id"],))
        connection.commit()
        now = datetime.now().astimezone().replace(hour=9)
        for user in (alice, quiet):
            project = create_project(connection, name=f"Projet de {user['email']}", owner_id=user["id"])
            actions.create_task(connection, project["id"], "echeance", "Dépôt", now + timedelta(days=1))
            actions.create_task(connection, project["id"], "echeance", "Plus tard", now + timedelta(days=20))

        assert reminders.send_due_reminders(connection, settings, now.replace(hour=7)) == 0  # trop tôt
        assert reminders.send_due_reminders(connection, settings, now) == 1
        assert reminders.send_due_reminders(connection, settings, now) == 0  # une fois par jour
    assert sent == ["tls", ("login", "plico"), ("alice@plico.local", "Plico : 1 échéance à suivre")]


# --- Clé d'IA personnelle -------------------------------------------------------------------

@needs_db
def test_own_ai_key_is_checked_encrypted_and_skips_the_quota(monkeypatch, tmp_path):
    secret = keys.new_secret_key()
    tested = []

    class OwnModel:  # le « fournisseur » de l'utilisateur
        context_tokens = 100_000

        def generate(self, system, prompt, schema=None):
            tested.append(prompt)
            return "OK"

        def chat(self, system, messages, tools):
            return AssistantTurn("Réponse avec ma clé.", [], "perso")

    class RefusedKey:  # le fournisseur refuse la clé
        context_tokens = 1

        def generate(self, system, prompt, schema=None):
            raise AuthError("invalid key", "xai")

    def fake_build(settings, provider, model, api_key):
        model = RefusedKey() if api_key == "cle-refusee-123" else OwnModel()
        return keys.OwnKeyGenerator(model, provider)

    monkeypatch.setattr(keys, "build_generator", fake_build)
    with fresh_db() as connection:
        accounts.create_user(connection, "k@plico.local", PASSWORD)
    platform = ScriptedModel([AssistantTurn("Réponse de Plico.", [], "plico")])
    app, client_class = _client(tmp_path, platform, inline=True, secret_key=secret, daily_ai_requests=1)
    kim = _login(app, client_class, "k@plico.local")
    pid = kim.post("/api/projects", json={"name": "Clé"}).json()["id"]

    assert kim.put("/api/me/ai-key", json={"provider": "compatible", "model": "m", "api_key": "x" * 10}).status_code == 422
    refused = kim.put("/api/me/ai-key", json={"provider": "xai", "model": "grok", "api_key": "cle-refusee-123"})
    assert refused.status_code == 502 and "Votre clé API personnelle (xai) est refusée" in refused.json()["detail"]
    saved = kim.put("/api/me/ai-key", json={"provider": "xai", "model": "grok", "api_key": "xai-secrete-9876"})
    assert saved.json() == {"provider": "xai", "model": "grok", "last4": "9876"} and tested
    me = kim.get("/api/me").json()
    assert me["ai_key"] == {"provider": "xai", "model": "grok", "last4": "9876"}
    assert "xai-secrete-9876" not in str(me)
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        stored = connection.execute("SELECT llm_key_encrypted FROM users").fetchone()[0]
    assert "xai-secrete-9876" not in stored  # chiffrée en base

    # Avec sa clé : ses réponses, et aucun quota consommé (le quota est de 1).
    for _ in range(2):
        with kim.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Bonjour"}) as response:
            last = [line for line in response.iter_lines() if line][-1]
        assert "Réponse avec ma clé." in last
    assert kim.get("/api/me").json()["usage"]["ia"] == 0

    # Clé retirée : retour au modèle de Plico, avec son quota.
    assert kim.delete("/api/me/ai-key").status_code == 200
    with kim.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Bonjour"}) as response:
        assert "Réponse de Plico." in [line for line in response.iter_lines() if line][-1]
    assert kim.post(f"/api/projects/{pid}/agent", json={"query": "Encore"}).status_code == 429


@needs_db
def test_keys_cannot_be_used_without_the_server_secret(tmp_path):
    with fresh_db() as connection:
        user = accounts.create_user(connection, "s@plico.local", PASSWORD)
        with pytest.raises(accounts.AppError, match="PLICO_SECRET_KEY"):
            keys.save_key(connection, _settings(), user["id"], "xai", "grok", "cle-quelconque", test=False)
        keys.save_key(connection, _settings(secret_key=keys.new_secret_key()), user["id"], "xai", "grok",
                      "cle-quelconque", test=False)
        with pytest.raises(accounts.AppError, match="plus lisible"):  # secret changé : clé à ressaisir
            keys.stored_key(connection, _settings(secret_key=keys.new_secret_key()), user["id"])


# --- Santé, en-têtes, ligne de commande ----------------------------------------------------

@needs_db
def test_health_check_and_security_headers(tmp_path):
    fresh_db().close()
    app, client_class = _client(tmp_path)
    response = client_class(app).get("/healthz")
    assert response.json() == {"ok": True}
    page = client_class(app).get("/")
    assert page.headers["x-frame-options"] == "DENY" and page.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_secret_key_is_a_valid_fernet_key():
    from cryptography.fernet import Fernet

    secret = keys.new_secret_key()
    assert Fernet(secret.encode()).decrypt(Fernet(secret.encode()).encrypt(b"x")) == b"x"
