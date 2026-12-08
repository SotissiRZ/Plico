"""Surveillance : journal des requêtes lentes, état du service, rien de personnel vers Sentry."""
import logging

from test_accounts import _app, _logged_in
from test_pipeline import fresh_db, needs_db

from plico import accounts, jobs, monitoring


def test_nothing_personal_is_sent_to_error_tracking():
    event = {
        "message": "Invitation non envoyée à salma@cabinet.ma",
        "request": {"method": "POST", "url": "https://plico.ma/api/auth/login?code=SECRET",
                    "data": {"password": "x"}, "headers": {"Cookie": "plico_session=abc"}},
        "user": {"ip_address": "1.2.3.4", "email": "salma@cabinet.ma"},
        "exception": {"values": [{"value": "refus pour a.b+c@d.co.uk",
                                  "stacktrace": {"frames": [{"function": "f", "vars": {"api_key": "AIza..."}}]}}]},
        "breadcrumbs": {"values": [{"message": "connexion de salma@cabinet.ma"}]},
    }
    cleaned = monitoring.before_send(event, {})
    text = repr(cleaned)
    for secret in ("salma@cabinet.ma", "a.b+c@d.co.uk", "SECRET", "password", "Cookie", "AIza", "1.2.3.4"):
        assert secret not in text
    assert cleaned["request"] == {"method": "POST", "url": "https://plico.ma/api/auth/login"}
    assert "[e-mail]" in cleaned["message"]


def test_without_a_dsn_nothing_is_sent_anywhere():
    from plico.config import Settings

    assert monitoring.init_sentry(Settings("postgresql://x"), "web") is False


def test_only_slow_or_failing_requests_reach_the_log(caplog):
    with caplog.at_level(logging.INFO, logger="plico.requetes"):
        monitoring.log_request("GET", "/api/projects", 200, 0.05)
        monitoring.log_request("GET", "/api/projects/{project_id}", 200, 4.2)
        monitoring.log_request("POST", "/api/projects/{project_id}/agent", 500, 0.3)
    assert [record.levelname for record in caplog.records] == ["WARNING", "ERROR"]
    assert "lente, 4.20 s" in caplog.records[0].getMessage()


@needs_db
def test_the_admin_sees_the_service_status_and_others_do_not(tmp_path):
    with fresh_db() as connection:
        admin = accounts.create_user(connection, "admin@plico.local", "mot-de-passe-solide", is_admin=True)
        accounts.create_user(connection, "membre@plico.local", "mot-de-passe-solide")
        failed = jobs.enqueue(connection, admin["id"], None, "veille", {})
        connection.execute("UPDATE jobs SET status = 'failed', error = 'Source injoignable', finished_at = now() "
                           "WHERE id = %s", (failed["id"],))
        connection.commit()
    app, client_class = _app(tmp_path)
    member = _logged_in(app, client_class, "membre@plico.local")
    assert member.get("/api/admin/status").status_code == 403

    admin_client = _logged_in(app, client_class, "admin@plico.local")
    status = admin_client.get("/api/admin/status").json()
    assert status["ok"] is False
    assert any("jamais donné signe de vie" in warning for warning in status["warnings"])
    assert any("1 tâche(s) en échec" in warning for warning in status["warnings"])
    assert status["recent_failures"][0]["error"] == "Source injoignable"
    assert status["database"]["max_connections"] > 0 and status["pool"]["size"] >= 1

    with fresh_db() as connection:  # base vidée, et le worker donne signe de vie : tout va bien
        monitoring.Heartbeat().beat(connection)
        status = monitoring.service_status(connection, app.state.worker.settings)
    assert status["ok"] is True and status["worker_silent_minutes"] == 0
