"""Comptes : chaque utilisateur ne voit que ses données ; invitations, connexion, quotas."""
import json
import os

import pytest
from test_agent import AssistantTurn, ScriptedModel
from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db, sample_pdf  # noqa: F401 (fixture)

from plico import accounts, actions
from plico.db import connect


def test_passwords_are_hashed_with_a_salt_and_checked_in_constant_time():
    first, second = accounts.hash_password("un mot de passe"), accounts.hash_password("un mot de passe")
    assert first != second and first.startswith("scrypt$")  # sel différent à chaque fois
    assert "un mot de passe" not in first
    assert accounts.check_password("un mot de passe", first)
    assert not accounts.check_password("un autre", first)
    assert not accounts.check_password("x", "pas-un-hache")
    with pytest.raises(accounts.AppError, match="trop court"):
        accounts.validate_credentials("a@b.fr", "court")
    with pytest.raises(accounts.AppError, match="e-mail"):
        accounts.validate_credentials("pas-un-email", "assez-long-pour-passer")


def _app(tmp_path, generator=None, **limits):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    settings = Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001",
                        embedding_dim=DIM, **limits)
    return create_app(settings, HashEmbedder(), generator, tmp_path / "pdfs", inline_jobs=True), TestClient


def _logged_in(app, client_class, email, password="mot-de-passe-solide"):
    client = client_class(app)
    assert client.post("/api/auth/login", json={"email": email, "password": password}).status_code == 200
    return client


@needs_db
def test_a_user_can_never_reach_another_users_data(sample_pdf, tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "alice@plico.local", "mot-de-passe-solide")
        accounts.create_user(connection, "bob@plico.local", "mot-de-passe-solide")
    model = ScriptedModel([AssistantTurn("Réponse sans outil.", [], "scenario")])
    app, client_class = _app(tmp_path, model)
    alice, bob = _logged_in(app, client_class, "alice@plico.local"), _logged_in(app, client_class, "bob@plico.local")

    # Alice remplit son projet.
    pid = alice.post("/api/projects", json={"name": "Secret d'Alice"}).json()["id"]
    with sample_pdf.open("rb") as f:
        doc = alice.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")}).json()["result"]
    with alice.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Bonjour"}) as response:
        cid = json.loads([line for line in response.iter_lines() if line][-1])["conversation_id"]
    task = alice.post(f"/api/projects/{pid}/tasks", json={"kind": "piece", "label": "Attestation"}).json()
    alice.put("/api/profile", json={"name": "Alice SARL"})
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        letter, _ = actions.draft_document("courrier", "Lettre", "Bonjour.", [])
        proposal = actions.create_proposal(connection, pid, "Lettre", [letter], "document")
        other = actions.create_proposal(connection, pid, "Lettre 2", [letter], "document")
    draft_id = alice.post(f"/api/proposals/{proposal['id']}/accept", json={}).json()["proposal"]["outcome"]["draft_id"]

    # Bob ne voit rien, et chaque accès direct par identifiant répond 404 (pas même « interdit »).
    assert bob.get("/api/projects").json() == [] and bob.get("/api/upcoming").json() == []
    assert bob.get("/api/profile").json()["name"] is None
    attempts = [
        ("get", f"/api/projects/{pid}", None), ("patch", f"/api/projects/{pid}", {"name": "piraté"}),
        ("get", f"/api/projects/{pid}/documents", None), ("get", f"/api/projects/{pid}/fiche", None),
        ("post", f"/api/projects/{pid}/search", {"query": "caution"}),
        ("post", f"/api/projects/{pid}/ask", {"query": "caution"}),
        ("post", f"/api/projects/{pid}/agent", {"query": "caution"}),
        ("get", f"/api/projects/{pid}/conversations", None), ("get", f"/api/conversations/{cid}", None),
        ("get", f"/api/documents/{doc['document_id']}/file", None),
        ("get", f"/api/projects/{pid}/tasks", None), ("patch", f"/api/tasks/{task['id']}", {"done": True}),
        ("get", f"/api/projects/{pid}/proposals", None), ("post", f"/api/proposals/{other['id']}/accept", {}),
        ("post", f"/api/proposals/{other['id']}/reject", None),
        ("get", f"/api/projects/{pid}/drafts", None), ("get", f"/api/drafts/{draft_id}/docx", None),
        ("patch", f"/api/drafts/{draft_id}", {"content": "piraté"}), ("get", f"/api/projects/{pid}/decision", None),
        ("delete", f"/api/drafts/{draft_id}", None), ("delete", f"/api/tasks/{task['id']}", None),
        ("delete", f"/api/conversations/{cid}", None), ("delete", f"/api/documents/{doc['document_id']}", None),
        ("delete", f"/api/projects/{pid}", None),
    ]
    for method, url, body in attempts:
        response = getattr(bob, method)(url, **({"json": body} if body is not None else {}))
        assert response.status_code == 404, (method, url, response.status_code)

    # Rien n'a bougé chez Alice.
    assert alice.get(f"/api/projects/{pid}").json()["name"] == "Secret d'Alice"
    assert alice.get(f"/api/projects/{pid}/documents").json()[0]["id"] == doc["document_id"]
    assert alice.get(f"/api/drafts/{draft_id}/docx").status_code == 200
    assert [p["status"] for p in alice.get(f"/api/projects/{pid}/proposals").json()] == ["en_attente", "validee"]

    # Sans session : rien du tout.
    anonymous = client_class(app)
    assert anonymous.get("/api/projects").status_code == 401
    assert anonymous.get("/api/me").status_code == 401
    assert anonymous.get(f"/api/documents/{doc['document_id']}/file").status_code == 401


@needs_db
def test_sign_up_needs_a_valid_unused_invitation(tmp_path):
    with fresh_db() as connection:
        admin = accounts.create_user(connection, "admin@plico.local", "mot-de-passe-solide", is_admin=True)
        expired_code, _ = accounts.create_invitation(connection, admin["id"], "périmée", days=1)
        connection.execute("UPDATE invitations SET expires_at = now() - interval '1 day'")
        connection.commit()
    app, client_class = _app(tmp_path)
    admin_client = _logged_in(app, client_class, "admin@plico.local")
    created = admin_client.post("/api/admin/invitations", json={"note": "Cabinet X"}).json()
    code = created["code"]
    assert code.startswith("PLICO-") and len(code) == 20

    visitor = client_class(app)
    signup = {"email": "Nouvelle@Plico.local", "password": "mot-de-passe-solide", "accept_terms": True}
    assert visitor.post("/api/auth/signup", json={**signup, "invitation": "PLICO-FAUX-FAUX-FAUX"}).status_code == 403
    assert visitor.post("/api/auth/signup", json={**signup, "invitation": expired_code}).status_code == 403
    assert visitor.post("/api/auth/signup", json={**signup, "password": "court", "invitation": code}).status_code == 422
    response = visitor.post("/api/auth/signup", json={**signup, "invitation": code.lower()})
    assert response.status_code == 201 and response.json()["email"] == "nouvelle@plico.local"
    assert visitor.get("/api/me").json()["is_admin"] is False  # connecté dès l'inscription
    again = client_class(app).post("/api/auth/signup", json={"email": "autre@plico.local", "accept_terms": True,
                                                            "password": "mot-de-passe-solide", "invitation": code})
    assert again.status_code == 403  # un code ne sert qu'une fois

    listed = admin_client.get("/api/admin/invitations").json()
    assert listed[0]["used_by_email"] == "nouvelle@plico.local" and "code_hash" not in listed[0]
    assert visitor.get("/api/admin/invitations").status_code == 403  # réservé à l'administrateur
    spare = admin_client.post("/api/admin/invitations", json={}).json()
    assert admin_client.delete(f"/api/admin/invitations/{spare['id']}").status_code == 200
    assert admin_client.delete(f"/api/admin/invitations/{listed[0]['id']}").status_code == 404  # déjà utilisée


@needs_db
def test_login_logout_throttling_and_password_change(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "carla@plico.local", "mot-de-passe-solide")
    app, client_class = _app(tmp_path)
    visitor = client_class(app)
    wrong = {"email": "carla@plico.local", "password": "mauvais"}
    unknown = visitor.post("/api/auth/login", json={"email": "inconnu@plico.local", "password": "x"})
    first = visitor.post("/api/auth/login", json=wrong)
    assert unknown.json()["detail"] == first.json()["detail"] == "E-mail ou mot de passe incorrect."
    for _ in range(4):
        visitor.post("/api/auth/login", json=wrong)
    assert visitor.post("/api/auth/login", json={**wrong, "password": "mot-de-passe-solide"}).status_code == 429

    # Compteur dans la base : un autre processus du serveur (ou un redémarrage) bloque aussi.
    app, client_class = _app(tmp_path)
    assert client_class(app).post("/api/auth/login", json={**wrong, "password": "mot-de-passe-solide"}).status_code == 429
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:  # les 15 minutes sont passées
        assert connection.execute("SELECT count(*) FROM rate_limits WHERE key_hash LIKE '%carla%'").fetchone()[0] == 0  # empreintes seulement
        connection.execute("DELETE FROM rate_limits WHERE scope = 'echecs_connexion'")
    laptop, phone = _logged_in(app, client_class, "carla@plico.local"), _logged_in(app, client_class, "carla@plico.local")
    cookie = laptop.cookies.get("plico_session")
    assert cookie and len(cookie) > 30
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        stored = connection.execute("SELECT token_hash FROM sessions").fetchall()
    assert cookie not in [row[0] for row in stored]  # la base ne garde que le haché

    assert laptop.post("/api/me/password", json={"current": "faux", "new": "nouveau-mot-de-passe"}).status_code == 403
    assert laptop.post("/api/me/password", json={"current": "mot-de-passe-solide",
                                                 "new": "nouveau-mot-de-passe"}).status_code == 200
    assert laptop.get("/api/me").status_code == 200 and phone.get("/api/me").status_code == 401  # autre appareil
    assert laptop.post("/api/auth/logout").status_code == 200
    assert laptop.get("/api/me").status_code == 401


@needs_db
def test_quotas_limit_ai_requests_and_imported_pages(sample_pdf, tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "dan@plico.local", "mot-de-passe-solide")
        accounts.create_user(connection, "admin@plico.local", "mot-de-passe-solide", is_admin=True)
    model = ScriptedModel([AssistantTurn("Première réponse.", [], "scenario")] * 3)
    app, client_class = _app(tmp_path, model, daily_ai_requests=1, daily_pages=3, max_pages_total=100)
    dan = _logged_in(app, client_class, "dan@plico.local")
    pid = dan.post("/api/projects", json={"name": "Quota"}).json()["id"]
    with sample_pdf.open("rb") as f:  # 3 pages : pile le quota du jour
        assert dan.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")}).status_code == 202
    with sample_pdf.open("rb") as f:
        refused = dan.post(f"/api/projects/{pid}/documents", files={"file": ("rc2.pdf", f, "application/pdf")})
    assert refused.status_code == 429 and "pages importées" in refused.json()["detail"]

    with dan.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Bonjour"}) as response:
        assert [line for line in response.iter_lines() if line][-1].startswith('{"type": "answer"')
    second = dan.post(f"/api/projects/{pid}/agent", json={"query": "Encore"})
    assert second.status_code == 429 and "1 requêtes à l'IA par jour" in second.json()["detail"]
    usage = dan.get("/api/me").json()
    assert usage["usage"] == {"ia": 1, "pages": 3} and usage["limits"]["ia"] == 1 and usage["pages_total"] == 3

    admin = _logged_in(app, client_class, "admin@plico.local")  # pas de quota pour l'administrateur
    admin_project = admin.post("/api/projects", json={"name": "Admin"}).json()["id"]
    for _ in range(2):
        with admin.stream("POST", f"/api/projects/{admin_project}/agent", json={"query": "Bonjour"}) as response:
            assert response.status_code == 200
    assert admin.get("/api/me").json()["limits"] is None


@needs_db
def test_deleting_an_account_removes_all_its_data_and_files(sample_pdf, tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "eve@plico.local", "mot-de-passe-solide")
    app, client_class = _app(tmp_path)
    eve = _logged_in(app, client_class, "eve@plico.local")
    pid = eve.post("/api/projects", json={"name": "À effacer"}).json()["id"]
    with sample_pdf.open("rb") as f:
        eve.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})
    eve.put("/api/profile", json={"name": "Eve"})
    assert (tmp_path / "pdfs" / str(pid) / "rc.pdf").is_file()

    assert eve.request("DELETE", "/api/me", json={"password": "faux"}).status_code == 403
    assert eve.request("DELETE", "/api/me", json={"password": "mot-de-passe-solide"}).json()["projects"] == 1
    assert not (tmp_path / "pdfs" / str(pid)).exists()
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        counts = [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("users", "projects", "documents", "chunks", "profiles", "sessions")]
    assert counts == [0, 0, 0, 0, 0, 0]
    assert eve.get("/api/me").status_code == 401


@needs_db
def test_first_admin_takes_over_projects_and_profile_from_before_accounts():
    from plico.db import create_project, list_projects

    with fresh_db() as connection:
        create_project(connection, name="Projet d'avant")
        connection.execute("INSERT INTO company_profile (id, name) VALUES (1, 'Ancienne entreprise')")
        connection.commit()
        admin = accounts.create_user(connection, "admin@plico.local", "mot-de-passe-solide", is_admin=True)
        assert accounts.claim_orphans(connection, admin["id"]) == 1
        assert [p["name"] for p in list_projects(connection, admin["id"])] == ["Projet d'avant"]
        assert actions.get_profile(connection, admin["id"])["name"] == "Ancienne entreprise"
        with pytest.raises(accounts.AppError, match="existe déjà"):
            accounts.create_user(connection, "ADMIN@plico.local", "mot-de-passe-solide")


@needs_db
def test_forgotten_password_link_works_once_and_reveals_nothing(tmp_path, monkeypatch):
    import re

    from plico import web

    mails = []
    monkeypatch.setattr(web, "send_mail", lambda settings, to, subject, body: mails.append((to, subject, body)))
    with fresh_db() as connection:
        accounts.create_user(connection, "oubli@plico.local", "ancien-mot-de-passe")
    app, client_class = _app(tmp_path)
    other_device = client_class(app)
    assert other_device.post("/api/auth/login", json={"email": "oubli@plico.local",
                                                      "password": "ancien-mot-de-passe"}).status_code == 200
    visitor = client_class(app)

    # Même réponse pour une adresse inconnue : rien ne dit qui a un compte, et aucun e-mail.
    unknown = visitor.post("/api/auth/forgot", json={"email": "personne@plico.local"})
    assert unknown.status_code == 200 and unknown.json() == {"sent": True} and mails == []

    def link():
        assert visitor.post("/api/auth/forgot", json={"email": "OUBLI@plico.local"}).json() == {"sent": True}
        to, subject, body = mails[-1]
        assert to == "oubli@plico.local" and "nouveau mot de passe" in subject
        return re.search(r"#/reset/([\w-]+)", body).group(1)

    first, token = link(), link()  # un nouveau lien annule le précédent
    assert visitor.post("/api/auth/reset", json={"token": first, "password": "nouveau-mot-de-passe"}).status_code == 400
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        stored = [row[0] for row in connection.execute("SELECT token_hash FROM password_resets")]
    assert token not in stored  # seul le haché est gardé

    # Mot de passe trop court : refusé, et le lien reste utilisable.
    assert visitor.post("/api/auth/reset", json={"token": token, "password": "court"}).status_code == 422
    done = visitor.post("/api/auth/reset", json={"token": token, "password": "nouveau-mot-de-passe"})
    assert done.status_code == 200 and visitor.get("/api/me").json()["email"] == "oubli@plico.local"  # connecté
    assert other_device.get("/api/me").status_code == 401  # les autres appareils sont déconnectés
    assert visitor.post("/api/auth/reset", json={"token": token, "password": "encore-un-autre"}).status_code == 400
    assert client_class(app).post("/api/auth/login", json={"email": "oubli@plico.local",
                                                           "password": "ancien-mot-de-passe"}).status_code == 401
    assert _logged_in(app, client_class, "oubli@plico.local", "nouveau-mot-de-passe").get("/api/me").status_code == 200


@needs_db
def test_reset_links_expire_and_are_limited_per_hour(tmp_path, monkeypatch):
    from plico import web

    mails = []
    monkeypatch.setattr(web, "send_mail", lambda settings, to, subject, body: mails.append(to))
    with fresh_db() as connection:
        accounts.create_user(connection, "limite@plico.local", "mot-de-passe-solide")
        _, token = accounts.request_password_reset(connection, "limite@plico.local")
        connection.execute("UPDATE password_resets SET expires_at = now() - interval '1 minute'")
        connection.commit()
        with pytest.raises(accounts.AppError, match="plus valable"):
            accounts.reset_password(connection, token, "nouveau-mot-de-passe")
    app, client_class = _app(tmp_path)
    visitor = client_class(app)
    for _ in range(3):  # 1 demande déjà faite + 3 : la 4e de l'heure n'envoie rien
        assert visitor.post("/api/auth/forgot", json={"email": "limite@plico.local"}).json() == {"sent": True}
    assert mails == ["limite@plico.local"] * 2
