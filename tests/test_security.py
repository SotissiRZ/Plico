"""Sécurité et gestion des comptes : administration, sessions, export, protections contre les attaques."""
import io
import json
import os
import zipfile

import pytest
from test_accounts import _app, _logged_in
from test_pipeline import HashEmbedder, fresh_db, needs_db, sample_pdf  # noqa: F401 (fixture)

from plico import accounts, jobs
from plico.db import connect

PASSWORD = "mot-de-passe-solide"


def test_easy_passwords_are_refused():
    for weak in ("motdepasse123", "AZERTYUIOP", "aaaabbbbaaaa", "jean.dupont"):
        with pytest.raises(accounts.AppError, match="trop facile"):
            accounts.validate_credentials("jean.dupont@plico.local", weak)
    with pytest.raises(accounts.AppError, match="trop long"):
        accounts.validate_credentials("a@plico.local", "x1y2z3" * 40)
    assert accounts.validate_credentials(" A@Plico.Local ", "une phrase de passe") == "a@plico.local"


@needs_db
def test_signing_up_requires_accepting_the_terms(tmp_path):
    with fresh_db() as connection:
        admin = accounts.create_user(connection, "admin@plico.local", PASSWORD, is_admin=True)
        code, _ = accounts.create_invitation(connection, admin["id"], "test")
    app, client_class = _app(tmp_path)
    visitor = client_class(app)
    body = {"email": "neuf@plico.local", "password": PASSWORD, "invitation": code}
    refused = visitor.post("/api/auth/signup", json=body)
    assert refused.status_code == 422 and "conditions" in refused.json()["detail"]
    assert visitor.post("/api/auth/signup", json={**body, "accept_terms": True}).status_code == 201
    assert visitor.get("/api/me").json()["terms_accepted_at"]


@needs_db
def test_an_admin_can_disable_and_enable_an_account(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "admin@plico.local", PASSWORD, is_admin=True)
        user = accounts.create_user(connection, "fred@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    admin, fred = _logged_in(app, client_class, "admin@plico.local"), _logged_in(app, client_class, "fred@plico.local")

    # Réservé à l'administrateur.
    for method, url in (("get", "/api/admin/users"), ("get", "/api/admin/audit"),
                        ("post", f"/api/admin/users/{user['id']}/disable"),
                        ("post", f"/api/admin/users/{user['id']}/reset-link")):
        assert getattr(fred, method)(url).status_code == 403, url

    listed = {u["email"]: u for u in admin.get("/api/admin/users").json()}
    assert listed["fred@plico.local"]["sessions"] == 1 and "password_hash" not in listed["fred@plico.local"]
    me = listed["admin@plico.local"]
    assert admin.post(f"/api/admin/users/{me['id']}/disable").status_code == 422  # jamais son propre compte

    assert admin.post(f"/api/admin/users/{user['id']}/disable").json()["disabled_at"]
    assert fred.get("/api/me").status_code == 401  # déconnecté partout
    refused = client_class(app).post("/api/auth/login", json={"email": "fred@plico.local", "password": PASSWORD})
    assert refused.status_code == 403 and "désactivé" in refused.json()["detail"]
    # Un mauvais mot de passe ne révèle pas que le compte est désactivé.
    wrong = client_class(app).post("/api/auth/login", json={"email": "fred@plico.local", "password": "pas-le-bon-du-tout"})
    assert wrong.status_code == 401

    link = admin.post(f"/api/admin/users/{user['id']}/reset-link").json()
    assert "#/reset/" in link["link"]
    token = link["link"].rsplit("/", 1)[1]
    # Le lien ne réactive pas un compte désactivé.
    assert client_class(app).post("/api/auth/reset", json={"token": token, "password": "un-autre-mot-de-passe"}).status_code == 403

    assert admin.post(f"/api/admin/users/{user['id']}/enable").json()["disabled_at"] is None
    assert _logged_in(app, client_class, "fred@plico.local").get("/api/me").status_code == 200  # mot de passe inchangé
    reset = client_class(app).post("/api/auth/reset", json={"token": token, "password": "un-autre-mot-de-passe"})
    assert reset.status_code == 200  # le lien n'avait pas été consommé

    events = [e["event"] for e in admin.get("/api/admin/audit").json()["events"]]
    for expected in ("compte_desactive", "compte_reactive", "connexion_refusee", "lien_reinitialisation", "connexion"):
        assert expected in events, expected


@needs_db
def test_a_user_sees_and_closes_their_sessions(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "gina@plico.local", PASSWORD)
        accounts.create_user(connection, "hugo@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    laptop = client_class(app, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130 Edg/130"})
    assert laptop.post("/api/auth/login", json={"email": "gina@plico.local", "password": PASSWORD}).status_code == 200
    phone, tablet = _logged_in(app, client_class, "gina@plico.local"), _logged_in(app, client_class, "gina@plico.local")
    hugo = _logged_in(app, client_class, "hugo@plico.local")

    sessions = laptop.get("/api/me/sessions").json()
    assert len(sessions) == 3 and sum(s["current"] for s in sessions) == 1
    current = next(s for s in sessions if s["current"])
    assert "Edg/130" in current["user_agent"] and current["ip"] and "token_hash" not in current

    # On ne ferme pas la session d'un autre compte.
    other = next(s for s in sessions if not s["current"])
    assert hugo.delete(f"/api/me/sessions/{other['id']}").status_code == 404
    assert laptop.delete(f"/api/me/sessions/{other['id']}").status_code == 200
    assert [phone.get("/api/me").status_code, tablet.get("/api/me").status_code].count(401) == 1

    assert laptop.post("/api/me/sessions/close-others").json()["closed"] == 1
    assert phone.get("/api/me").status_code == tablet.get("/api/me").status_code == 401
    assert laptop.get("/api/me").status_code == 200 and hugo.get("/api/me").status_code == 200


@needs_db
def test_exporting_an_account_gives_all_its_data_and_files(sample_pdf, tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "ines@plico.local", PASSWORD)
        accounts.create_user(connection, "jules@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    ines, jules = _logged_in(app, client_class, "ines@plico.local"), _logged_in(app, client_class, "jules@plico.local")
    pid = ines.post("/api/projects", json={"name": "Projet d'Ines"}).json()["id"]
    with sample_pdf.open("rb") as f:
        ines.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})
    ines.put("/api/profile", json={"name": "Ines SARL"})
    jules.post("/api/projects", json={"name": "Projet de Jules"})

    response = ines.get("/api/me/export")
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert {"LISEZMOI.txt", "donnees.json", f"projets/{pid}/rc.pdf"} <= set(archive.namelist())
    data = json.loads(archive.read("donnees.json"))
    assert [p["name"] for p in data["projets"]] == ["Projet d'Ines"]  # rien de Jules
    assert data["mon_entreprise"][0]["name"] == "Ines SARL" and data["documents"][0]["filename"] == "rc.pdf"
    raw = archive.read("donnees.json").decode()
    assert "password_hash" not in raw and "token_hash" not in raw and "llm_key_encrypted" not in raw
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert connection.execute("SELECT count(*) FROM audit_log WHERE event = 'export_donnees'").fetchone()[0] == 1


@needs_db
def test_requests_from_other_sites_are_refused(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "kim@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    kim = _logged_in(app, client_class, "kim@plico.local")
    attack = {"name": "Créé par un autre site"}
    for headers in ({"Origin": "https://pirate.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Origin": "http://testserver.pirate.example"}):
        refused = kim.post("/api/projects", json=attack, headers=headers)
        assert refused.status_code == 403 and "ne vient pas de Plico" in refused.json()["detail"], headers
    assert kim.get("/api/projects").json() == []
    # Lecture seule : pas concernée ; même origine : acceptée.
    assert kim.get("/api/projects", headers={"Origin": "https://pirate.example"}).status_code == 200
    assert kim.post("/api/projects", json=attack, headers={"Origin": "http://testserver",
                                                           "Sec-Fetch-Site": "same-origin"}).status_code == 201


@needs_db
def test_oversized_requests_and_floods_are_stopped(tmp_path, monkeypatch):
    from plico import web

    monkeypatch.setattr(web, "send_mail", lambda *args: None)
    with fresh_db() as connection:
        accounts.create_user(connection, "lea@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    lea = _logged_in(app, client_class, "lea@plico.local")
    huge = lea.post("/api/projects", content=b"{" + b" " * (3 * 1024 * 1024) + b"}",
                    headers={"Content-Type": "application/json"})
    assert huge.status_code == 413 and huge.json()["detail"] == "Requête trop volumineuse."

    visitor = client_class(app)
    answers = [visitor.post("/api/auth/forgot", json={"email": f"x{i}@plico.local"}).status_code for i in range(6)]
    assert answers == [200] * 5 + [429]  # 5 demandes par heure et par adresse IP
    assert "réessayez" in visitor.post("/api/auth/forgot", json={"email": "y@plico.local"}).json()["detail"]


@needs_db
def test_a_file_whose_content_does_not_match_its_extension_is_refused(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "max@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    user = _logged_in(app, client_class, "max@plico.local")
    fake = user.post("/api/company-documents", data={"kind": "registre_commerce"},
                     files={"file": ("rccm.pdf", b"<script>alert(1)</script>", "application/pdf")})
    assert fake.status_code == 422 and "ne correspond pas" in fake.json()["detail"]
    assert user.get("/api/company-documents").json()["documents"] == []
    assert not any(p.is_file() for p in (tmp_path / "pdfs").rglob("*"))  # fichier effacé


@needs_db
def test_errors_and_legal_pages_are_in_french(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "noe@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    user = _logged_in(app, client_class, "noe@plico.local")
    assert user.get("/api/pas-une-route").json() == {"detail": "Introuvable."}
    assert user.put("/api/projects").json()["detail"] == "Action non permise ici."
    assert user.get("/api/projects/999999").status_code == 404
    for page, title in (("conditions", "Conditions d'utilisation"), ("confidentialite", "Politique de confidentialité")):
        response = client_class(app).get(f"/legal/{page}")
        assert response.status_code == 200 and title in response.text
    assert client_class(app).get("/legal/../web.py").status_code == 404
    assert client_class(app).get("/legal/autre").status_code == 404
    assert user.get("/api/me").headers["cache-control"] == "no-store"


@needs_db
def test_the_worker_clears_out_old_data(tmp_path):
    from test_production import _settings

    with fresh_db() as connection:
        user = accounts.create_user(connection, "olga@plico.local", PASSWORD)
        accounts.audit(connection, "connexion", user["id"])
        accounts.audit(connection, "connexion", user["id"])
        connection.execute("UPDATE audit_log SET created_at = now() - interval '400 days' WHERE id = "
                           "(SELECT min(id) FROM audit_log)")
        accounts.open_session(connection, user["id"])
        accounts.open_session(connection, user["id"])
        connection.execute("UPDATE sessions SET expires_at = now() - interval '1 hour' WHERE id = "
                           "(SELECT min(id) FROM sessions)")
        connection.commit()
        worker = jobs.Worker(_settings(), tmp_path, HashEmbedder, None)
        assert worker.housekeeping(connection, force=True) == 2
        assert worker.housekeeping(connection) == 0  # pas avant six heures
        assert connection.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
