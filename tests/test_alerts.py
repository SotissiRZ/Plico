"""Alertes e-mail des portails : lecture, vérification, avis privés, relève IMAP, API."""
import json
import os
from datetime import date
from email.message import EmailMessage

import pytest
from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db

from plico import accounts, actions, alerts, veille
from plico.config import Settings
from plico.errors import ServiceUnavailable

PASSWORD = "mot-de-passe-solide"
TODAY = date(2026, 12, 1)


def _email(to="alertes+abc234defghj@plico.test", html=True, message_id="<m1@portail.ma>") -> bytes:
    message = EmailMessage()
    message["From"] = "Portail des marchés publics <alertes@marchespublics.gov.ma>"
    message["To"], message["Subject"], message["Message-ID"] = to, "Nouveaux avis : informatique", message_id
    message["Date"] = "Tue, 01 Dec 2026 07:00:00 +0000"
    text = ("Avis d'appel d'offres ouvert n° 45/2026/MEF : maintenance du parc informatique.\n"
            "Acheteur : Ministère de l'Économie. Date limite : 15 décembre 2026 à 10 heures.\n"
            "Consulter : https://portail.test/avis/45")
    message.set_content(text)
    if html:
        message.add_alternative("<p>Avis d'appel d'offres ouvert n° 45/2026/MEF : maintenance du parc informatique.</p>"
                                "<p>Date limite : 15 décembre 2026 à 10 heures.</p>"
                                '<p><a href="https://portail.test/avis/45">Consulter l\'avis</a></p>', subtype="html")
    return message.as_bytes()


class AlertReader:
    """Faux modèle : un avis exact, un avis à la référence et au lien inventés, un titre vide."""

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    def generate(self, system, prompt, schema=None):
        self.calls += 1
        if self.fail:
            raise ServiceUnavailable("surchargé")
        if schema is not None and schema.__name__ == "NoticeScores":
            import re

            ids = re.findall(r'<avis id="(\d+)">', prompt)
            return json.dumps({"notes": [{"id": int(i), "score": 80, "raisons": ["Informatique"]} for i in ids]})
        return json.dumps({"avis": [
            {"titre": "Maintenance du parc informatique", "acheteur": "Ministère de l'Économie", "pays": "Maroc",
             "type": "Appel d'offres ouvert", "reference": "n° 45/2026/MEF", "date_limite": "15 décembre 2026 à 10 heures",
             "date_limite_iso": "2026-12-15T10:00", "lien": "https://portail.test/avis/45", "resume": "Lot unique."},
            {"titre": "Avis imaginaire", "pays": "Atlantide", "reference": "n° 999/INVENTE",
             "lien": "https://piege.test/connexion", "resume": "?"},
            {"titre": "  ", "resume": "vide"},
        ]})


# --- Lecture et vérification -----------------------------------------------------------------

def test_email_is_read_as_text_with_links_and_recipients():
    email = alerts.parse_email(_email())
    assert email["sender"] == "alertes@marchespublics.gov.ma" and email["message_id"] == "<m1@portail.ma>"
    assert "alertes+abc234defghj@plico.test" in email["recipients"]
    assert "n° 45/2026/MEF" in email["text"] and "https://portail.test/avis/45" in email["text"]
    html_only = EmailMessage()
    html_only["From"], html_only["Subject"] = "x@y.z", "Alerte"
    html_only.set_content('<p>Avis <b>45</b></p><a href="https://portail.test/a">voir</a><script>alert(1)</script>',
                          subtype="html")
    text = alerts.parse_email(html_only.as_bytes())["text"]
    assert "voir (https://portail.test/a)" in text and "alert(1)" not in text
    with pytest.raises(alerts.AppError):
        alerts.parse_email(b"x" * (alerts.MAX_EMAIL_BYTES + 1))


def test_extracted_notices_are_checked_against_the_email():
    notices = alerts.extract_notices(alerts.parse_email(_email()), AlertReader(), user_id=7, today=TODAY)
    assert [n["title"] for n in notices] == ["Maintenance du parc informatique", "Avis imaginaire"]
    real, invented = notices
    assert real["verified"] and real["country"] == "Maroc" and real["url"] == "https://portail.test/avis/45"
    assert real["deadline"].astimezone().strftime("%d/%m/%Y %H:%M") == "15/12/2026 10:00"
    assert real["owner_id"] == 7 and real["sender"] == "alertes@marchespublics.gov.ma"
    assert not invented["verified"] and invented["url"] is None and invented["country"] is None  # rien d'inventé


def test_alert_address_has_a_private_code():
    settings = Settings("postgresql://x/x", alert_address="alertes@plico.test")
    assert alerts.alert_address(settings, "k7m2q9xh4tpw") == "alertes+k7m2q9xh4tpw@plico.test"
    assert alerts.alert_address(Settings("postgresql://x/x"), "k7m2q9xh4tpw") is None


# --- Avis privés, relève de la boîte, API ---------------------------------------------------------

@needs_db
def test_alert_notices_are_private_and_read_once():
    with fresh_db() as connection:
        alice = accounts.create_user(connection, "alice@plico.local", PASSWORD)
        bob = accounts.create_user(connection, "bob@plico.local", PASSWORD)
        for user in (alice, bob):
            actions.save_profile(connection, user["id"], name="X", description="Maintenance informatique")
            actions.save_watch(connection, user["id"], True, ["Burkina Faso"], None)  # pas le Maroc
        token = alerts.ensure_token(connection, alice["id"])
        assert len(token) == 12 and alerts.ensure_token(connection, alice["id"]) == token
        assert alerts.ensure_token(connection, alice["id"], renew=True) != token
        email = alerts.parse_email(_email())
        reader = AlertReader()
        assert alerts.ingest(connection, alice["id"], email, reader, HashEmbedder()) == 2
        assert alerts.ingest(connection, alice["id"], email, reader, HashEmbedder()) == 0  # même message : ignoré
        assert reader.calls == 1
        # Alice voit l'avis de SON alerte, même hors de ses pays ; Bob ne le voit jamais.
        assert veille.match_user(connection, alice["id"], actions.get_profile(connection, alice["id"]),
                                 HashEmbedder(), reader) == 2
        assert veille.match_user(connection, bob["id"], actions.get_profile(connection, bob["id"]),
                                 HashEmbedder(), reader) == 0
        assert [a["notices"] for a in alerts.recent_alerts(connection, alice["id"])] == [2]


class FakeIMAP:
    """Boîte simulée : des messages numérotés, et les drapeaux posés par Plico."""

    def __init__(self, messages):
        self.messages, self.seen = messages, []

    def __call__(self, host, port):
        return self

    def login(self, user, password):
        self.logged = (user, password)

    def select(self, folder):
        self.folder = folder

    def search(self, charset, criterion):
        return "OK", [b" ".join(str(i).encode() for i in range(1, len(self.messages) + 1))]

    def fetch(self, number, parts):
        return "OK", [(b"1 (RFC822)", self.messages[int(number) - 1]), b")"]

    def store(self, number, command, flags):
        self.seen.append(int(number))

    def logout(self):
        pass


@needs_db
def test_mailbox_is_polled_and_each_alert_goes_to_its_account():
    settings = Settings(os.environ["TEST_DATABASE_URL"], alert_address="alertes@plico.test", imap_host="imap.test",
                        imap_user="alertes", imap_password="x")
    with fresh_db() as connection:
        user = accounts.create_user(connection, "carla@plico.local", PASSWORD)
        token = alerts.ensure_token(connection, user["id"])
        box = FakeIMAP([_email(to=f"alertes+{token}@plico.test"),
                        _email(to="alertes+inconnu999zz@plico.test", message_id="<m2@x>")])
        assert alerts.poll_mailbox(connection, settings, AlertReader(), HashEmbedder(), box) == {user["id"]: 2}
        assert box.seen == [1, 2] and box.logged == ("alertes", "x") and box.folder == "INBOX"
        # Modèle indisponible : l'e-mail reste non lu, il sera relu au prochain passage.
        later = FakeIMAP([_email(to=f"alertes+{token}@plico.test", message_id="<m3@x>")])
        assert alerts.poll_mailbox(connection, settings, AlertReader(fail=True), HashEmbedder(), later) == {}
        assert later.seen == []
        assert connection.execute("SELECT count(*) FROM alert_emails").fetchone()[0] == 1


@needs_db
def test_watch_api_for_pasted_alerts(tmp_path):
    from fastapi.testclient import TestClient

    from plico.web import create_app

    with fresh_db() as connection:
        for email in ("d@plico.local", "e@plico.local"):
            user = accounts.create_user(connection, email, PASSWORD)
            actions.save_profile(connection, user["id"], name="X", description="Maintenance informatique")
            actions.save_watch(connection, user["id"], True, [], None)
    app = create_app(Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001",
                              embedding_dim=DIM, alert_address="alertes@plico.test"),
                     HashEmbedder(), AlertReader(), tmp_path / "pdfs", inline_jobs=True)
    dana, eve = TestClient(app), TestClient(app)
    for client, email in ((dana, "d@plico.local"), (eve, "e@plico.local")):
        assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200

    page = dana.get("/api/veille").json()
    address = page["alerts"]["address"]
    assert address.startswith("alertes+") and address.endswith("@plico.test") and not page["alerts"]["mailbox"]
    assert eve.get("/api/veille").json()["alerts"]["address"] != address  # une adresse par compte
    assert dana.post("/api/veille/alerts", json={"text": "court"}).status_code == 422
    eml = dana.post("/api/veille/alerts/file", files={"file": ("alerte.eml", _email())}).json()
    assert eml["status"] == "done" and eml["result"] == {"added": 2, "scored": 2}
    pasted = dana.post("/api/veille/alerts", json={"text": alerts.parse_email(_email())["text"]}).json()
    assert pasted["result"]["added"] == 0  # le même avis, reçu deux fois : enregistré une seule fois
    titles = [m["title"] for m in dana.get("/api/veille").json()["matches"]]
    assert "Maintenance du parc informatique" in titles
    assert eve.get("/api/veille").json()["matches"] == []  # les alertes de Dana ne sont qu'à elle
    renewed = dana.post("/api/veille/alerts/address").json()["address"]
    assert renewed != address and dana.get("/api/veille").json()["alerts"]["address"] == renewed
    notice = next(m for m in dana.get("/api/veille").json()["matches"] if m["source"] == "alerte_email")
    assert notice["sender"] == "alertes@marchespublics.gov.ma"
    created = dana.post(f"/api/veille/{notice['id']}/project").json()  # l'avis d'une alerte devient un projet
    assert created["job"]["status"] == "done" and created["project"]["name"] == notice["title"]


def test_pasted_text_without_headers_is_taken_as_is():
    email = alerts.pasted_email("Avis n° 12 : fourniture d'ordinateurs, date limite le 20 décembre 2026.")
    assert email["sender"] is None and email["subject"] == "Alerte collée" and "n° 12" in email["text"]
    full = alerts.pasted_email(_email().decode())
    assert full["sender"] == "alertes@marchespublics.gov.ma"
