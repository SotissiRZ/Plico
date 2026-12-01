"""Rappels d'échéances par e-mail : un récapitulatif par compte et par jour, envoyé par le worker.

Sans serveur d'e-mails configuré (SMTP_HOST vide, en développement), le message est écrit dans
le journal au lieu d'être envoyé : on peut tout tester sans compte chez un fournisseur d'e-mails.
"""
import logging
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage

import psycopg
from psycopg.rows import dict_row

from plico.actions import KINDS
from plico.config import Settings

log = logging.getLogger(__name__)
HORIZON_DAYS = 3  # échéances à rappeler : en retard, ou dans les 3 prochains jours


def send_mail(settings: Settings, to: str, subject: str, body: str) -> bool:
    """Envoie un e-mail texte. Renvoie False s'il n'a été qu'écrit dans le journal."""
    if not settings.smtp_host:
        log.info("E-mail non envoyé (SMTP_HOST vide) — à : %s — objet : %s\n%s", to, subject, body)
        return False
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = settings.smtp_from, to, subject
    message.set_content(body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
        smtp.starttls()  # chiffrement de la connexion avant d'envoyer l'identifiant
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(message)
    return True


def due_items(connection: psycopg.Connection, user_id: int, now: datetime) -> list[dict]:
    """Échéances non faites du compte : en retard, ou dans les HORIZON_DAYS prochains jours."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT t.label, t.kind, t.due_at, p.id AS project_id, p.name AS project_name "
            "FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE p.owner_id = %s AND NOT t.done AND t.due_at IS NOT NULL AND t.due_at <= %s "
            "ORDER BY t.due_at", (user_id, now + timedelta(days=HORIZON_DAYS))).fetchall()


def digest(items: list[dict], now: datetime, public_url: str) -> tuple[str, str]:
    """Objet et texte du récapitulatif, groupé : en retard, aujourd'hui, prochains jours."""
    today = now.date()
    groups = {"En retard": [], "Aujourd'hui": [], f"Dans les {HORIZON_DAYS} prochains jours": []}
    for item in items:
        day = item["due_at"].astimezone().date()
        key = "En retard" if item["due_at"] < now else "Aujourd'hui" if day == today else list(groups)[2]
        groups[key].append(item)
    late = len(groups["En retard"])
    subject = f"Plico : {len(items)} échéance{'s' if len(items) > 1 else ''} à suivre" + (
        f" dont {late} en retard" if late else "")
    lines = ["Bonjour,", "", "Voici les échéances de vos appels d'offres :"]
    for title, group in groups.items():
        if group:
            lines += ["", f"{title} :"]
            for item in group:
                when = f"{item['due_at'].astimezone():%d/%m/%Y}"
                if (item["due_at"].astimezone().hour, item["due_at"].astimezone().minute) != (0, 0):
                    when += f" à {item['due_at'].astimezone():%H:%M}"
                lines.append(f"- {when} · {item['label']} ({KINDS[item['kind']].lower()}) — {item['project_name']}")
                lines.append(f"  {public_url}/#/p/{item['project_id']}/suivi")
    lines += ["", "Ces rappels se désactivent dans Plico, « Mon compte ».", "", "— Plico"]
    return subject, "\n".join(lines)


def send_due_reminders(connection: psycopg.Connection, settings: Settings, now: datetime | None = None) -> int:
    """Envoie les récapitulatifs du jour qui n'ont pas encore été envoyés. Renvoie leur nombre.

    Appelée régulièrement par le worker ; ne fait rien avant l'heure prévue. Le journal
    (reminder_log) garantit un seul envoi par compte et par jour, même après un redémarrage."""
    now = now or datetime.now().astimezone()
    if now.hour < settings.reminder_hour:
        return 0
    users = connection.execute(
        "SELECT u.id, u.email FROM users u WHERE u.email_reminders AND NOT EXISTS "
        "(SELECT 1 FROM reminder_log r WHERE r.user_id = u.id AND r.day = %s)", (now.date(),)).fetchall()
    sent = 0
    for user_id, email in users:
        items = due_items(connection, user_id, now)
        if items:
            subject, body = digest(items, now, settings.public_url)
            try:
                send_mail(settings, email, subject, body)
            except (OSError, smtplib.SMTPException) as error:  # réessayé au prochain passage
                log.warning("Rappel non envoyé à %s : %s", email, error)
                continue
            sent += 1
        connection.execute("INSERT INTO reminder_log (user_id, day, items) VALUES (%s, %s, %s) "
                           "ON CONFLICT DO NOTHING", (user_id, now.date(), len(items)))
        connection.commit()
    return sent
