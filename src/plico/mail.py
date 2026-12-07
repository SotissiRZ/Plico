"""Envoi d'e-mails (rappels d'échéances, mot de passe oublié, veille du matin).

Trois façons, choisies par la configuration :
- l'API HTTPS de Brevo (BREVO_API_KEY) : nécessaire là où le SMTP sortant est bloqué, comme sur
  Railway (offres Free, Trial et Hobby) ;
- un serveur SMTP (SMTP_HOST), par exemple sur un serveur avec Docker Compose ;
- rien de configuré (développement) : le message est écrit dans le journal au lieu d'être envoyé,
  et on peut tout tester sans compte chez un fournisseur d'e-mails.

Un échec d'envoi lève toujours une OSError (MailError) : les appelants la rattrapent et réessaient
au passage suivant, quelle que soit la façon d'envoyer.
"""
import logging
import smtplib
from email.message import EmailMessage
from email.utils import parseaddr

import httpx

from plico.config import Settings

log = logging.getLogger(__name__)
BREVO_URL = "https://api.brevo.com/v3/smtp/email"


class MailError(OSError):
    """L'e-mail n'est pas parti (service injoignable, clé refusée, adresse rejetée…)."""


def send_mail(settings: Settings, to: str, subject: str, body: str, transport: httpx.BaseTransport | None = None) -> bool:
    """Envoie un e-mail texte. Renvoie False s'il n'a été qu'écrit dans le journal."""
    if settings.brevo_api_key:
        _send_brevo(settings, to, subject, body, transport)
        return True
    if settings.smtp_host:
        _send_smtp(settings, to, subject, body)
        return True
    log.info("E-mail non envoyé (ni BREVO_API_KEY ni SMTP_HOST) — à : %s — objet : %s\n%s", to, subject, body)
    return False


def _send_brevo(settings: Settings, to: str, subject: str, body: str, transport: httpx.BaseTransport | None) -> None:
    name, address = parseaddr(settings.smtp_from)
    payload = {"sender": {"email": address, **({"name": name} if name else {})},
               "to": [{"email": to}], "subject": subject, "textContent": body}
    try:
        with httpx.Client(transport=transport, timeout=30) as client:
            response = client.post(BREVO_URL, json=payload,
                                   headers={"api-key": settings.brevo_api_key, "accept": "application/json"})
    except httpx.HTTPError as error:
        raise MailError(f"Brevo injoignable : {error}") from error
    if response.status_code >= 300:
        # Le message de Brevo (expéditeur non validé, clé refusée…) aide à corriger la configuration ;
        # il ne contient ni la clé ni le texte de l'e-mail.
        try:
            detail = response.json().get("message", "")
        except ValueError:
            detail = response.text[:200]
        raise MailError(f"Brevo a refusé l'envoi ({response.status_code}) : {detail}")


def _send_smtp(settings: Settings, to: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = settings.smtp_from, to, subject
    message.set_content(body)
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
            smtp.starttls()  # chiffrement de la connexion avant d'envoyer l'identifiant
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(message)
    except smtplib.SMTPException as error:
        raise MailError(f"Serveur SMTP : {error}") from error
