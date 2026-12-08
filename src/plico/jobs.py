"""Traitements en arrière-plan : une file de tâches dans PostgreSQL, et le worker qui la vide.

Pourquoi : importer un gros PDF (OCR, embeddings) ou rédiger une fiche prend de 10 secondes à
plusieurs minutes. Dans une requête web, c'est fragile (un proxy coupe la connexion, l'onglet
est fermé, le serveur redémarre) et cela bloque un processus du serveur. La requête se contente
donc de mettre une tâche en file et de répondre aussitôt ; la page suit son avancement.

Comment :
- la file est la table `jobs` ; un worker prend la plus ancienne tâche prête avec
  `FOR UPDATE SKIP LOCKED` : plusieurs workers peuvent tourner sans jamais prendre la même ;
- une tâche « en cours » depuis trop longtemps (worker arrêté net) est reprise ;
- une panne passagère (fournisseur d'IA surchargé, base injoignable) est réessayée plus tard,
  au plus MAX_ATTEMPTS fois ; une erreur définitive (PDF illisible…) échoue tout de suite ;
- le message d'échec est celui que verrait l'utilisateur, jamais une trace technique ;
- le worker envoie aussi les rappels d'échéances (plico/reminders.py) et fait la veille du
  matin (plico/veille.py).
"""
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import PurePosixPath

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from plico import accounts, actions, alerts, dossier, monitoring, veille
from plico import db as store
from plico.config import Settings
from plico.errors import AppError, ServiceUnavailable, explain
from plico.fiche import LABELS, build_fiche
from plico.ingest import ingest_pdf
from plico.storage import Storage

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 60
LOCK_MINUTES = 30  # au-delà, la tâche « en cours » est considérée comme abandonnée
IDLE_SECONDS = 1.0
REMINDER_CHECK_SECONDS = 600
VEILLE_CHECK_SECONDS = 600
ALERTS_CHECK_SECONDS = 600
HOUSEKEEPING_SECONDS = 6 * 3600
# Ménage : ce qui n'a plus de raison d'être gardé (durées annoncées dans la politique de confidentialité).
HOUSEKEEPING = (
    "DELETE FROM audit_log WHERE created_at < now() - interval '365 days'",
    "DELETE FROM usage_events WHERE created_at < now() - interval '400 days'",
    "DELETE FROM alert_emails WHERE received_at < now() - interval '365 days'",
    "DELETE FROM jobs WHERE status IN ('done', 'failed') AND finished_at < now() - interval '30 days'",
    "DELETE FROM sessions WHERE expires_at < now()",
    "DELETE FROM password_resets WHERE expires_at < now() - interval '1 day'",
    "DELETE FROM access_requests WHERE handled_at < now() - interval '90 days'",
    "DELETE FROM rate_limits WHERE expires_at < now()",
)
_COLUMNS = "id, user_id, project_id, kind, status, result, error, attempts, created_at, started_at, finished_at"


def _jsonb(value) -> Jsonb:
    return Jsonb(value, dumps=lambda obj: json.dumps(obj, default=str))  # dates en texte


def enqueue(connection: psycopg.Connection, user_id: int, project_id: int | None, kind: str,
            payload: dict) -> dict:
    with connection.cursor(row_factory=dict_row) as cursor:
        job = cursor.execute(
            f"INSERT INTO jobs (user_id, project_id, kind, payload) VALUES (%s, %s, %s, %s) RETURNING {_COLUMNS}",
            (user_id, project_id, kind, _jsonb(payload))).fetchone()
    connection.commit()
    return job


def get_job(connection: psycopg.Connection, job_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_COLUMNS} FROM jobs WHERE id = %s", (job_id,)).fetchone()


def claim(connection: psycopg.Connection, job_id: int | None = None) -> dict | None:
    """Prend une tâche prête (la plus ancienne, ou celle demandée) et la marque « en cours »."""
    with connection.cursor(row_factory=dict_row) as cursor:
        job = cursor.execute(
            f"""UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = now(),
                       locked_until = now() + make_interval(mins => {LOCK_MINUTES})
                WHERE id = (SELECT id FROM jobs
                            WHERE (status = 'queued' AND run_after <= now()
                                   OR status = 'running' AND locked_until < now())
                              AND (%(job)s::bigint IS NULL OR id = %(job)s)
                            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING {_COLUMNS}, payload""", {"job": job_id}).fetchone()
    connection.commit()
    return job


def _finish(connection: psycopg.Connection, job_id: int, result: dict) -> None:
    connection.execute("UPDATE jobs SET status = 'done', result = %s, error = NULL, finished_at = now(), "
                       "locked_until = NULL WHERE id = %s", (_jsonb(result), job_id))
    connection.commit()


def _fail(connection: psycopg.Connection, job: dict, message: str, retry: bool) -> None:
    if retry and job["attempts"] < MAX_ATTEMPTS:
        connection.execute(
            "UPDATE jobs SET status = 'queued', error = %s, locked_until = NULL, "
            "run_after = now() + make_interval(secs => %s) WHERE id = %s",
            (f"{message} Nouvel essai dans une minute.", RETRY_DELAY_SECONDS, job["id"]))
    else:
        connection.execute("UPDATE jobs SET status = 'failed', error = %s, finished_at = now(), "
                           "locked_until = NULL WHERE id = %s", (message, job["id"]))
    connection.commit()


class Worker:
    """Exécute les tâches. `embedder` et `generators` sont injectables (tests)."""

    def __init__(self, settings: Settings, storage: Storage, embedder_factory: Callable, generators,
                 fetcher_factory: Callable = veille.Fetcher, sources_factory: Callable = veille.default_sources):
        self.settings, self.storage = settings, storage
        self.embedder_factory = embedder_factory  # fonction -> embedder de Plico
        self.generators = generators  # keys.GeneratorResolver
        self.fetcher_factory, self.sources_factory = fetcher_factory, sources_factory
        self.last_reminder_check = self.last_veille_check = self.last_alerts_check = 0.0
        self.last_housekeeping = 0.0
        self.heartbeat = monitoring.Heartbeat()  # l'administrateur voit si le worker tourne

    # --- Les traitements -------------------------------------------------------------

    def _import(self, connection, job: dict) -> dict:
        """PDF déposé par l'utilisateur : lecture, OCR, index ; puis rangé dans le projet."""
        staged = job["payload"]["staged"]
        if not self.storage.exists(staged):
            raise AppError("Le fichier envoyé n'est plus disponible : renvoie-le.", 410)
        with self.storage.local_file(staged) as path:  # lecture et OCR sur un fichier local
            result = ingest_pdf(connection, path, self.embedder_factory(), job["project_id"])
        name = PurePosixPath(staged).name
        self.storage.move(staged, f"{job['project_id']}/{name}")
        self.storage.delete_prefix(str(PurePosixPath(staged).parent))
        accounts.record_usage(connection, job["user_id"], "pages", result["pages"])
        return result

    def _fiche(self, connection, job: dict) -> dict:
        generator, own_key = self.generators.for_user(connection, job["user_id"])
        built = build_fiche(connection, job["project_id"], self.embedder_factory(), generator)
        saved = store.save_fiche(connection, job["project_id"], built)
        if not own_key:  # avec sa propre clé, l'utilisateur ne consomme pas le quota de Plico
            accounts.record_usage(connection, job["user_id"], "ia")
        return {"fiche": saved, "labels": LABELS}

    def _veille(self, connection, job: dict) -> dict:
        """Veille à la demande d'un compte : nouveaux avis, puis tri pour ce compte."""
        return self.run_veille(connection, job["user_id"])

    def run_veille(self, connection, user_id: int | None = None) -> dict:
        """Collecte (commune), puis tri pour un compte ou pour tous ceux qui ont activé la veille.

        Les bulletins sont lus avec le modèle de Plico ; le tri d'un compte utilise sa clé s'il en a une.
        Sans aucun compte à servir, rien n'est collecté : pas d'appel au modèle pour personne."""
        profiles = {uid: actions.get_profile(connection, uid) for uid in ([user_id] if user_id else [
            row[0] for row in connection.execute("SELECT user_id FROM profiles WHERE watch_enabled ORDER BY user_id")])}
        profiles = {uid: p for uid, p in profiles.items() if p["watch_enabled"] and veille.watch_text(p).strip()}
        if not profiles:
            log.info("Veille : aucun compte ne l'a activée avec un profil rempli, rien à collecter")
            return {"added": {}, "scored": 0, "mailed": 0}
        added = veille.collect(connection, self.sources_factory(self.generators.platform()),
                               self.fetcher_factory(), self.embedder_factory())
        scored, mailed = {}, 0
        for uid, profile in profiles.items():
            generator, _own_key = self.generators.for_user(connection, uid)
            scored[uid] = veille.match_user(connection, uid, profile, self.embedder_factory(), generator)
            if user_id is None and profile["watch_email"]:  # e-mail du matin : veille quotidienne seulement
                email = connection.execute("SELECT email FROM users WHERE id = %s", (uid,)).fetchone()[0]
                try:
                    mailed += bool(veille.send_digest(connection, self.settings, uid, email))
                except OSError as error:  # serveur d'e-mails injoignable : les avis restent à envoyer
                    log.warning("E-mail de veille non envoyé à %s : %s", email, error)
        return {"added": added, "scored": scored.get(user_id, sum(scored.values())), "mailed": mailed}

    def _notice_import(self, connection, job: dict) -> dict:
        """« Créer le projet » : l'avis devient le premier document du projet, puis est indexé."""
        notice = veille.get_notice(connection, job["payload"]["notice_id"])
        if notice is None:
            raise AppError("Cet avis n'est plus disponible.", 410)
        filename, content = veille.notice_document(self.fetcher_factory(), notice)
        staged = stage_key(job["project_id"], filename)
        self.storage.write(staged, content)
        return self._import(connection, {**job, "payload": {"staged": staged, "filename": filename}})

    def _bid_match(self, connection, job: dict) -> dict:
        """Dossier de réponse : le modèle suggère quelle pièce fournit chaque exigence."""
        generator, own_key = self.generators.for_user(connection, job["user_id"])
        count = dossier.suggest(connection, store.get_project(connection, job["project_id"]), generator)
        if count and not own_key:
            accounts.record_usage(connection, job["user_id"], "ia")
        return {"suggested": count}

    def _alert_import(self, connection, job: dict) -> dict:
        """Alerte collée (ou fichier .eml) : avis extraits pour ce compte, puis tri aussitôt."""
        generator, _own_key = self.generators.for_user(connection, job["user_id"])
        payload = job["payload"]
        email = (alerts.parse_email(payload["raw"].encode("utf-8", errors="replace")) if payload.get("raw")
                 else alerts.pasted_email(payload["text"]))
        added = alerts.ingest(connection, job["user_id"], email, generator, self.embedder_factory())
        scored = veille.match_user(connection, job["user_id"], actions.get_profile(connection, job["user_id"]),
                                   self.embedder_factory(), generator)
        return {"added": added, "scored": scored}

    def housekeeping(self, connection: psycopg.Connection, force: bool = False) -> int:
        """Efface les données périmées (journaux anciens, tâches terminées, sessions expirées…)."""
        if not force and time.monotonic() - self.last_housekeeping < HOUSEKEEPING_SECONDS:
            return 0
        self.last_housekeeping = time.monotonic()
        removed = sum(connection.execute(sql).rowcount for sql in HOUSEKEEPING)
        connection.commit()
        return removed

    def check_alerts(self, connection: psycopg.Connection) -> None:
        """Relève la boîte des alertes e-mail (si elle est configurée), puis trie pour les comptes concernés."""
        if not self.settings.imap_host or time.monotonic() - self.last_alerts_check < ALERTS_CHECK_SECONDS:
            return
        self.last_alerts_check = time.monotonic()
        try:
            added = alerts.poll_mailbox(connection, self.settings, self.generators.platform(), self.embedder_factory())
        except Exception:
            connection.rollback()
            log.exception("Relève des alertes e-mail interrompue")
            return
        for user_id, count in added.items():
            if count:
                generator, _own_key = self.generators.for_user(connection, user_id)
                veille.match_user(connection, user_id, actions.get_profile(connection, user_id),
                                  self.embedder_factory(), generator)

    def run(self, connection: psycopg.Connection, job: dict) -> None:
        handlers = {"import": self._import, "fiche": self._fiche, "veille": self._veille,
                    "notice_import": self._notice_import, "bid_match": self._bid_match,
                    "alert_import": self._alert_import}
        try:
            result = handlers[job["kind"]](connection, job)
        except Exception as error:
            connection.rollback()
            known = explain(error)
            if known is None:  # un bug : détail dans le journal, message générique pour l'utilisateur
                reference = uuid.uuid4().hex[:8]
                log.error("Tâche %s (%s) en erreur [%s]", job["id"], job["kind"], reference, exc_info=error)
                _fail(connection, job, f"Erreur inattendue (référence {reference}).", retry=False)
            else:
                log.warning("Tâche %s (%s) : %s", job["id"], job["kind"], known)
                _fail(connection, job, str(known), retry=isinstance(known, ServiceUnavailable))
            if job["kind"] == "import" and not isinstance(known, ServiceUnavailable) and "staged" in job["payload"]:
                self.storage.delete_prefix(str(PurePosixPath(job["payload"]["staged"]).parent))
            return
        _finish(connection, job["id"], result)

    # --- La boucle -----------------------------------------------------------------------

    def run_once(self, connection: psycopg.Connection, job_id: int | None = None) -> bool:
        job = claim(connection, job_id)
        if job is None:
            return False
        self.run(connection, job)
        return True

    def check_reminders(self, connection: psycopg.Connection) -> None:
        from plico.reminders import send_due_reminders

        if time.monotonic() - self.last_reminder_check >= REMINDER_CHECK_SECONDS:
            self.last_reminder_check = time.monotonic()
            sent = send_due_reminders(connection, self.settings)
            if sent:
                log.info("%s rappel(s) d'échéances envoyé(s)", sent)

    def check_veille(self, connection: psycopg.Connection) -> None:
        """Une veille par jour, après PLICO_VEILLE_HOUR ; plusieurs workers ne la font qu'une fois."""
        if time.monotonic() - self.last_veille_check < VEILLE_CHECK_SECONDS:
            return
        self.last_veille_check = time.monotonic()
        if datetime.now().astimezone().hour < self.settings.veille_hour or not veille.claim_daily_run(connection):
            return
        try:
            report = self.run_veille(connection)
            log.info("Veille du jour : %s nouveaux avis, %s notés", report["added"], report["scored"])
        except Exception:
            connection.rollback()
            log.exception("Veille du jour interrompue")

    def run_forever(self, stop: threading.Event) -> None:
        log.info("Worker démarré : traitements en arrière-plan et rappels d'échéances")
        while not stop.is_set():
            try:
                with store.connect(self.settings.database_url) as connection:
                    while not stop.is_set():
                        self.heartbeat.beat(connection)
                        if not self.run_once(connection):
                            self.check_veille(connection)
                            self.check_alerts(connection)
                            self.housekeeping(connection)
                            self.check_reminders(connection)
                            stop.wait(IDLE_SECONDS)
            except psycopg.OperationalError as error:  # base arrêtée : on attend qu'elle revienne
                log.warning("Worker : base de données injoignable (%s), nouvel essai dans 10 s", error)
                stop.wait(10)
            except psycopg.errors.UndefinedTable:  # tables pas encore créées (init-db en cours)
                log.warning("Worker : base pas encore initialisée (python -m plico init-db), nouvel essai dans 10 s")
                stop.wait(10)


def stage_key(project_id: int, filename: str) -> str:
    """Emplacement d'attente d'un PDF envoyé : un dossier unique, pour garder le nom du fichier.

    Il est dans le stockage commun (disque ou R2) : le worker, qui peut tourner sur une autre
    machine que l'application, y retrouve le fichier."""
    return f"{project_id}/.incoming/{uuid.uuid4().hex}/{filename}"
