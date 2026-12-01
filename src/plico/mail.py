"""Envoi d'e-mails (rappels d'échéances, mot de passe oublié).

Sans serveur d'e-mails configuré (SMTP_HOST vide, en développement), le message est écrit dans
le journal au lieu d'être envoyé : on peut tout tester sans compte chez un fournisseur d'e-mails.
"""
import logging
import smtplib
from email.message import EmailMessage

from plico.config import Settings

log = logging.getLogger(__name__)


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
