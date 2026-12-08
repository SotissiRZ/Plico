"""Site public : page d'accueil pour les visiteurs, demandes d'accès traitées par l'administrateur."""
import functools
import os

from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db

from plico import accounts
from plico.db import connect

PASSWORD = "mot-de-passe-solide"
REQUEST = {"name": "Karima Alaoui", "email": "Karima@Exemple.ma", "company": "BTP Atlas", "profile": "entreprise",
           "country": "Maroc", "message": "Marchés de voirie.", "accept_privacy": True}


def _app(tmp_path, **overrides):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    settings = Settings(os.environ.get("TEST_DATABASE_URL", "postgresql://x/x"), embedding_model="gemini-embedding-001",
                        embedding_dim=DIM, public_url="https://plico.exemple", **overrides)
    # Site en HTTPS : le cookie de session est « Secure », le client de test passe donc en HTTPS lui aussi.
    return create_app(settings, HashEmbedder(), None, tmp_path / "pdfs", inline_jobs=True),         functools.partial(TestClient, base_url="https://testserver")


def _logged_in(app, client_class, email):
    client = client_class(app)
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    return client


def test_visitors_get_the_landing_page_and_the_app_lives_at_app(tmp_path):
    app, client_class = _app(tmp_path)  # sans cookie de session : aucune base nécessaire
    client = client_class(app)
    home = client.get("/")
    assert home.status_code == 200 and "Demander un accès" in home.text and 'id="auth"' not in home.text
    assert 'id="auth"' in client.get("/app").text
    logo = client.get("/assets/logo.svg")
    assert logo.headers["content-type"].startswith("image/svg+xml") and "<svg" in logo.text
    assert client.get("/assets/index.html").status_code == 404  # seuls les fichiers prévus sont servis
    assert "Disallow: /app" in client.get("/robots.txt").text
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]


@needs_db
def test_the_public_site_stays_reachable_once_logged_in(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "u@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    home = _logged_in(app, client_class, "u@plico.local").get("/")
    assert "Demander un accès" in home.text and 'id="auth"' not in home.text  # le site, pas l'application
    for path in ("/", "/app", "/legal/conditions"):  # une nouvelle version s'affiche sans vider le cache
        assert client_class(app).get(path).headers["cache-control"] == "no-cache"


@needs_db
def test_an_access_request_becomes_an_invitation_that_opens_an_account(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr("plico.web.send_mail", lambda settings, to, subject, body: sent.append((to, subject, body)) or True)
    with fresh_db() as connection:
        accounts.create_user(connection, "admin@plico.local", PASSWORD, is_admin=True)
        accounts.create_user(connection, "membre@plico.local", PASSWORD)
    app, client_class = _app(tmp_path)
    visitor = client_class(app)

    assert visitor.post("/api/access-requests", json={**REQUEST, "accept_privacy": False}).status_code == 422
    assert visitor.post("/api/access-requests", json={**REQUEST, "profile": "pirate"}).status_code == 422
    assert visitor.post("/api/access-requests", json=REQUEST).json() == {"ok": True}
    assert visitor.post("/api/access-requests", json=REQUEST).json() == {"ok": True}  # renvoyée : pas de doublon
    robot = {**REQUEST, "email": "robot@spam.test", "website": "http://spam.test"}
    assert visitor.post("/api/access-requests", json=robot).json() == {"ok": True}  # champ piège : ignorée
    assert [(to, subject) for to, subject, _ in sent] == [("admin@plico.local", "Plico : demande d'accès de Karima Alaoui")]

    member, admin = _logged_in(app, client_class, "membre@plico.local"), _logged_in(app, client_class, "admin@plico.local")
    assert member.get("/api/admin/access-requests").status_code == 403
    listed = admin.get("/api/admin/access-requests").json()["requests"]
    assert [(r["email"], r["status"], r["organization"]) for r in listed] == [("karima@exemple.ma", "nouvelle", "BTP Atlas")]

    invited = admin.post(f"/api/admin/access-requests/{listed[0]['id']}/invite").json()
    assert invited["emailed"] and invited["link"] == f"https://plico.exemple/app#/inscription/{invited['code']}"
    assert sent[-1][0] == "karima@exemple.ma" and invited["link"] in sent[-1][2]
    assert admin.post(f"/api/admin/access-requests/{listed[0]['id']}/invite").status_code == 409  # une seule fois
    assert admin.get("/api/admin/access-requests").json()["requests"][0]["status"] == "invitee"

    newcomer = client_class(app)
    created = newcomer.post("/api/auth/signup", json={"email": "karima@exemple.ma", "password": "une phrase bien longue",
                                                     "invitation": invited["code"], "accept_terms": True})
    assert created.status_code == 201

    # Une demande refusée ne part pas par e-mail, et la personne peut en refaire une plus tard.
    visitor.post("/api/access-requests", json={**REQUEST, "email": "autre@exemple.ma"})
    other = [r for r in admin.get("/api/admin/access-requests").json()["requests"] if r["status"] == "nouvelle"][0]
    count = len(sent)
    assert admin.post(f"/api/admin/access-requests/{other['id']}/decline").status_code == 200
    assert len(sent) == count
    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        connection.execute("UPDATE access_requests SET handled_at = now() - interval '91 days'")
        connection.commit()
        app.state.worker.housekeeping(connection, force=True)
        assert connection.execute("SELECT count(*) FROM access_requests").fetchone()[0] == 0  # effacées après 90 jours


@needs_db
def test_access_requests_are_rate_limited(tmp_path):
    fresh_db().close()
    app, client_class = _app(tmp_path)
    visitor = client_class(app)
    codes = [visitor.post("/api/access-requests", json={**REQUEST, "email": f"p{i}@exemple.ma"}).status_code
             for i in range(6)]
    assert codes == [202] * 5 + [429]
