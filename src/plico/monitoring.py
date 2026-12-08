"""Surveillance : savoir que quelque chose ne va pas avant qu'un utilisateur ne l'écrive.

Trois outils, du plus simple au plus complet :
- le journal : chaque requête lente ou en erreur y laisse une ligne (méthode, route, code, durée) ;
- l'état du service (page Administration) : file des tâches, worker, base, sources de veille ;
- Sentry, si SENTRY_DSN est renseignée : chaque erreur inattendue y arrive avec sa pile d'appels,
  et Sentry prévient par e-mail. Rien de personnel n'y part : ni adresse e-mail, ni contenu de
  requête, ni variable locale (qui pourrait contenir une clé d'IA ou un mot de passe).
"""
import logging
import re
import time

import psycopg
from psycopg.rows import dict_row

from plico import db as store
from plico import veille
from plico.config import Settings

log = logging.getLogger("plico.requetes")

SLOW_REQUEST_SECONDS = 3.0  # au-delà, la requête est notée dans le journal
WORKER_SILENT_MINUTES = 5  # le worker donne signe de vie chaque minute ; au-delà, il est sans doute arrêté
QUEUE_LATE_MINUTES = 5  # une tâche qui attend plus longtemps : le worker ne suit plus
HEARTBEAT_SECONDS = 60
HEARTBEAT = "_worker"  # ligne de source_state qui sert de « signe de vie » au worker

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def log_request(method: str, route: str, status: int, seconds: float) -> None:
    """Une ligne par requête lente ou en erreur serveur ; les autres ne laissent pas de trace."""
    if status >= 500:
        log.error("%s %s : erreur %s en %.2f s", method, route, status, seconds)
    elif seconds >= SLOW_REQUEST_SECONDS:
        log.warning("%s %s : lente, %.2f s (code %s)", method, route, seconds, status)


# --- Sentry (facultatif) -----------------------------------------------------------------

def _scrub(value):
    """Remplace toute adresse e-mail, à n'importe quelle profondeur de l'événement."""
    if isinstance(value, str):
        return _EMAIL.sub("[e-mail]", value)
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def before_send(event: dict, _hint: dict) -> dict:
    """Dernier filtre avant l'envoi à Sentry : on ne garde de la requête que la méthode et la route."""
    request = event.get("request")
    if isinstance(request, dict):
        event["request"] = {"method": request.get("method"), "url": str(request.get("url", "")).split("?")[0]}
    event.pop("user", None)
    for exception in (event.get("exception") or {}).get("values", []):
        for frame in (exception.get("stacktrace") or {}).get("frames", []):
            frame.pop("vars", None)
    return _scrub(event)


def init_sentry(settings: Settings, role: str) -> bool:
    """Active Sentry si SENTRY_DSN est renseignée (role : « web » ou « worker »)."""
    if not settings.sentry_dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        # Une ligne ERROR du journal (bug d'une tâche du worker, e-mail non parti…) devient un
        # événement Sentry ; les lignes ordinaires ne partent pas, sauf en contexte d'une erreur.
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=logging.INFO)],
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        server_name=f"plico-{role}",  # pas le nom de la machine
        traces_sample_rate=0,  # erreurs seulement, pas de mesure de performance
        max_request_body_size="never",
        data_collection={
            "user_info": False, "cookies": {"mode": "off"}, "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [], "url_query_params": {"mode": "off"}, "gen_ai": {"inputs": False, "outputs": False},
            "database_query_data": False, "stack_frame_variables": False,
        },
        before_send=before_send,
        before_breadcrumb=lambda crumb, _hint: _scrub(crumb),
    )
    return True


# --- Signe de vie du worker ----------------------------------------------------------------

class Heartbeat:
    """Le worker note l'heure dans la base au plus une fois par minute : l'administrateur voit s'il tourne."""

    def __init__(self):
        self.last = 0.0

    def beat(self, connection: psycopg.Connection) -> None:
        if time.monotonic() - self.last < HEARTBEAT_SECONDS:
            return
        self.last = time.monotonic()
        connection.execute(
            "INSERT INTO source_state (source, last_run_at) VALUES (%s, now()) "
            "ON CONFLICT (source) DO UPDATE SET last_run_at = now()", (HEARTBEAT,))
        connection.commit()


# --- État du service (page Administration) -------------------------------------------------

def _minutes(seconds) -> int | None:
    return None if seconds is None else int(seconds // 60)


def service_status(connection: psycopg.Connection, settings: Settings) -> dict:
    """Ce qu'un administrateur doit voir d'un coup d'œil, avec la liste des points à surveiller."""
    with connection.cursor(row_factory=dict_row) as cursor:
        jobs = cursor.execute(
            "SELECT count(*) FILTER (WHERE status = 'queued') AS queued, "
            "count(*) FILTER (WHERE status = 'running') AS running, "
            "count(*) FILTER (WHERE status = 'failed' AND finished_at > now() - interval '24 hours') AS failed_24h, "
            "count(*) FILTER (WHERE status = 'done' AND finished_at > now() - interval '24 hours') AS done_24h, "
            "extract(epoch FROM now() - min(created_at) FILTER (WHERE status = 'queued' AND run_after <= now())) "
            "AS oldest_wait FROM jobs").fetchone()
        failures = cursor.execute(
            "SELECT kind, error, finished_at FROM jobs WHERE status = 'failed' "
            "AND finished_at > now() - interval '24 hours' ORDER BY finished_at DESC LIMIT 5").fetchall()
        worker = cursor.execute(
            "SELECT extract(epoch FROM now() - last_run_at) AS silent FROM source_state WHERE source = %s",
            (HEARTBEAT,)).fetchone()
        database = cursor.execute(
            "SELECT pg_database_size(current_database()) AS size, "
            "(SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()) AS connections, "
            "current_setting('max_connections')::int AS max_connections").fetchone()
    sources = [{key: source[key] for key in ("label", "last_run_at", "last_items", "last_error")}
               for source in veille.source_status(connection)]
    pool =store.pool(settings.database_url, settings.db_pool_size).get_stats()
    silent = _minutes(worker["silent"]) if worker else None
    oldest = _minutes(jobs["oldest_wait"])

    warnings = []
    if silent is None:
        warnings.append("Le worker n'a encore jamais donné signe de vie : imports, fiches et veille n'avancent pas.")
    elif silent >= WORKER_SILENT_MINUTES:
        warnings.append(f"Le worker ne donne plus signe de vie depuis {silent} min : vérifiez qu'il tourne.")
    if oldest is not None and oldest >= QUEUE_LATE_MINUTES:
        warnings.append(f"Une tâche attend depuis {oldest} min : le worker ne suit plus.")
    if jobs["failed_24h"]:
        warnings.append(f"{jobs['failed_24h']} tâche(s) en échec ces dernières 24 h.")
    if database["connections"] >= 0.8 * database["max_connections"]:
        warnings.append(f"{database['connections']} connexions ouvertes sur {database['max_connections']} "
                        "permises par la base : réduisez PLICO_DB_POOL_SIZE ou PLICO_WEB_WORKERS.")
    for source in sources:
        if source["last_error"]:
            warnings.append(f"Veille, {source['label']} : {source['last_error']}")
    return {
        "ok": not warnings,
        "warnings": warnings,
        "jobs": {key: jobs[key] for key in ("queued", "running", "failed_24h", "done_24h")},
        "oldest_wait_minutes": oldest,
        "recent_failures": failures,
        "worker_silent_minutes": silent,
        "database": database,
        "pool": {"size": pool.get("pool_size", 0), "available": pool.get("pool_available", 0),
                 "waiting": pool.get("requests_waiting", 0), "max": settings.db_pool_size},
        "sources": sources,
        "error_tracking": bool(settings.sentry_dsn),
    }
