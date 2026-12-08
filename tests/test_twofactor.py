"""Double authentification : codes TOTP (RFC 6238), codes de secours, administration protégée."""
import base64

from test_accounts import _app, _logged_in
from test_pipeline import fresh_db, needs_db

from plico import accounts, twofactor
from plico.keys import new_secret_key

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()  # le secret des exemples de la RFC 6238


def test_codes_match_the_reference_values_of_the_standard():
    # RFC 6238, annexe B (SHA-1), réduits à 6 chiffres : 94287082, 07081804, 89005924
    for moment, expected in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924")):
        assert twofactor.code_at(RFC_SECRET, twofactor.current_step(moment)) == expected


def test_a_code_is_accepted_once_with_thirty_seconds_of_clock_drift():
    now = 1_800_000_000
    step = twofactor.current_step(now)
    previous = twofactor.code_at(RFC_SECRET, step - 1)
    assert twofactor.matching_step(RFC_SECRET, previous, None, now) == step - 1  # horloge en retard de 30 s
    assert twofactor.matching_step(RFC_SECRET, twofactor.code_at(RFC_SECRET, step - 2), None, now) is None
    current = twofactor.code_at(RFC_SECRET, step)
    assert twofactor.matching_step(RFC_SECRET, current[:3] + " " + current[3:], None, now) == step  # « 123 456 »
    assert twofactor.matching_step(RFC_SECRET, current, step, now) is None  # déjà utilisé : pas de rejeu
    assert twofactor.matching_step(RFC_SECRET, "12345", None, now) is None
    assert twofactor.matching_step(RFC_SECRET, "abcdef", None, now) is None


def test_the_qr_code_carries_the_standard_address_and_stays_on_the_server():
    uri = twofactor.provisioning_uri(RFC_SECRET, "salma@cabinet.ma")
    assert uri.startswith("otpauth://totp/Plico%3Asalma%40cabinet.ma?") and f"secret={RFC_SECRET}" in uri
    assert twofactor.qr_code(uri).startswith("data:image/svg+xml")  # image intégrée, aucun service extérieur


@needs_db
def test_two_factor_protects_login_admin_and_password_reset(tmp_path, monkeypatch):
    clock = [twofactor.current_step()]
    monkeypatch.setattr(twofactor, "current_step", lambda now=None: clock[0])
    with fresh_db() as connection:
        accounts.create_user(connection, "admin@plico.local", "mot-de-passe-solide", is_admin=True)
    app, client_class = _app(tmp_path, secret_key=new_secret_key(), admin_2fa_required=True)
    other_device = _logged_in(app, client_class, "admin@plico.local")
    admin = _logged_in(app, client_class, "admin@plico.local")

    # Sans double authentification, l'administration reste fermée.
    blocked = admin.get("/api/admin/users")
    assert blocked.status_code == 403 and "double authentification" in blocked.json()["detail"]
    assert admin.get("/api/me").json()["two_factor"]["required"] is True

    setup = admin.post("/api/me/2fa/start").json()
    secret = setup["secret"]
    assert setup["qr"].startswith("data:image/svg+xml") and secret in setup["uri"]
    assert admin.post("/api/me/2fa/confirm", json={"code": "000000"}).status_code == 400
    confirmed = admin.post("/api/me/2fa/confirm", json={"code": twofactor.code_at(secret, clock[0])}).json()
    recovery = confirmed["recovery_codes"]
    assert len(recovery) == 8 and confirmed["closed_sessions"] == 1
    assert other_device.get("/api/me").status_code == 401  # la session ouverte avant le code est fermée
    assert admin.get("/api/admin/users").status_code == 200
    assert admin.get("/api/me").json()["two_factor"]["recovery_codes_left"] == 8

    # En base : secret chiffré, codes de secours hachés.
    with _connect() as connection:
        stored = connection.execute("SELECT totp_secret_encrypted FROM users").fetchone()[0]
        hashes = [row[0] for row in connection.execute("SELECT code_hash FROM recovery_codes").fetchall()]
    assert secret not in stored and not set(recovery) & set(hashes)

    # Connexion : le mot de passe ne suffit plus.
    visitor = client_class(app)
    login = {"email": "admin@plico.local", "password": "mot-de-passe-solide"}
    asked = visitor.post("/api/auth/login", json=login)
    assert asked.status_code == 401 and asked.json()["needs_code"] is True
    assert visitor.get("/api/me").status_code == 401
    replay = visitor.post("/api/auth/login", json={**login, "code": twofactor.code_at(secret, clock[0])})
    assert replay.status_code == 401 and "déjà utilisé" in replay.json()["detail"]  # code de la confirmation
    clock[0] += 1
    assert visitor.post("/api/auth/login", json={**login, "code": twofactor.code_at(secret, clock[0])}).status_code == 200

    # Un code de secours sert une fois, et la trace en reste au journal.
    backup = client_class(app)
    assert backup.post("/api/auth/login", json={**login, "code": recovery[0].upper()}).status_code == 200
    assert client_class(app).post("/api/auth/login", json={**login, "code": recovery[0]}).status_code == 401
    events = [event["event"] for event in admin.get("/api/admin/audit").json()["events"]]
    assert "code_secours_utilise" in events and "double_auth_activee" in events

    # Le lien « mot de passe oublié » change le mot de passe, mais ne connecte pas : il faut encore le code.
    with _connect() as connection:
        _user, token = accounts.request_password_reset(connection, "admin@plico.local")
    reset_client = client_class(app)
    reset = reset_client.post("/api/auth/reset", json={"token": token, "password": "nouveau-mot-de-passe"})
    assert reset.json() == {"changed": True, "needs_login": True}
    assert reset_client.get("/api/me").status_code == 401

    assert backup.get("/api/me").status_code == 401  # la réinitialisation a fermé toutes les sessions
    clock[0] += 1
    again = client_class(app)
    assert again.post("/api/auth/login", json={"email": "admin@plico.local", "password": "nouveau-mot-de-passe",
                                               "code": twofactor.code_at(secret, clock[0])}).status_code == 200

    # Retirer la protection : mot de passe ET code.
    clock[0] += 1
    code = twofactor.code_at(secret, clock[0])
    assert again.post("/api/me/2fa/disable", json={"password": "faux", "code": code}).status_code == 403
    assert again.post("/api/me/2fa/disable", json={"password": "nouveau-mot-de-passe", "code": code}).status_code == 200
    assert again.get("/api/admin/users").status_code == 403  # de nouveau fermée


@needs_db
def test_without_an_encryption_key_two_factor_cannot_be_enabled(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "membre@plico.local", "mot-de-passe-solide")
    app, client_class = _app(tmp_path)
    member = _logged_in(app, client_class, "membre@plico.local")
    assert member.get("/api/me").json()["two_factor"] == {"available": False, "required": False,
                                                          "recovery_codes_left": 0}
    refused = member.post("/api/me/2fa/start")
    assert refused.status_code == 503 and "PLICO_SECRET_KEY" in refused.json()["detail"]


def _connect():
    import os

    from plico.db import connect

    return connect(os.environ["TEST_DATABASE_URL"])
