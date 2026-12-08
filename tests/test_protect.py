"""Protections face aux attaques : adresse IP derrière le proxy, taille des requêtes, scripts, HTTPS."""
import os
import re

from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db

from plico.db import connect

REQUEST = {"name": "Visiteur", "email": "v@exemple.ma", "profile": "entreprise", "accept_privacy": True}


def _client(tmp_path, trust_proxy=False, **overrides):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    settings = Settings(os.environ.get("TEST_DATABASE_URL", "postgresql://x/x"), embedding_model="gemini-embedding-001",
                        embedding_dim=DIM, **overrides)
    app = create_app(settings, HashEmbedder(), None, tmp_path / "pdfs", inline_jobs=True, trust_proxy=trust_proxy)
    return TestClient(app)


@needs_db
def test_a_forged_forwarded_address_does_not_escape_the_rate_limit(tmp_path):
    fresh_db().close()
    client = _client(tmp_path, trust_proxy=True)
    # Le robot invente une adresse à chaque requête ; le proxy ajoute la vraie, à droite.
    codes = [client.post("/api/access-requests", json={**REQUEST, "email": f"v{i}@exemple.ma"},
                         headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"}).status_code for i in range(6)]
    assert codes == [202] * 5 + [429]
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        ips = {row[0] for row in connection.execute("SELECT ip FROM access_requests")}
    assert ips == {"203.0.113.7"}  # l'adresse vue par le proxy, pas celle inventée


def test_a_body_without_length_is_still_capped(tmp_path):
    client = _client(tmp_path)

    def chunks():  # envoi « par morceaux » : aucun Content-Length à vérifier d'avance
        for _ in range(40):
            yield b"x" * 100_000

    response = client.post("/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413 and response.json()["detail"] == "Requête trop volumineuse."


def test_pages_run_only_the_sites_own_scripts(tmp_path):
    client = _client(tmp_path, public_url="https://plico.exemple")
    for path in ("/", "/app"):
        page = client.get(path)
        policy = page.headers["content-security-policy"]
        assert "script-src 'self';" in policy and "unsafe-inline' ;" not in policy
        assert "'unsafe-inline'" not in policy.split("script-src")[1].split(";")[0]
        assert not re.search(r"<script(?![^>]*\bsrc=)", page.text)  # aucun script écrit dans la page
        assert not re.search(r"\son[a-z]+=\"", page.text)  # ni gestionnaire onclick="…"
        assert page.headers["strict-transport-security"].startswith("max-age=")
    script = client.get("/assets/app.js")
    assert script.headers["content-type"].startswith("text/javascript") and "startApp()" in script.text
    assert not re.search(r"\son[a-z]+=\"", script.text)  # les gabarits non plus (bloqués par la politique)


@needs_db
def test_https_site_sets_a_secure_session_cookie(tmp_path):
    from plico import accounts

    with fresh_db() as connection:
        accounts.create_user(connection, "s@plico.local", "mot-de-passe-solide")
    client = _client(tmp_path, public_url="https://plico.exemple")  # PLICO_SECURE_COOKIES oublié
    response = client.post("/api/auth/login", json={"email": "s@plico.local", "password": "mot-de-passe-solide"})
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie


@needs_db
def test_line_breaks_cannot_reach_an_email_subject(tmp_path):
    fresh_db().close()
    client = _client(tmp_path)
    client.post("/api/access-requests", json={**REQUEST, "name": "Ali\r\nBcc: victime@exemple.ma"})
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        assert connection.execute("SELECT name FROM access_requests").fetchone()[0] == "Ali Bcc: victime@exemple.ma"
