"""Demandes d'accès : un visiteur de la page d'accueil demande une invitation, l'administrateur répond.

- la demande est publique (sans compte) : bornée par adresse IP, avec un champ piège pour les robots ;
- la réponse est la même que l'adresse ait déjà un compte, une demande en cours ou rien : la page ne
  révèle pas qui utilise Plico ;
- accepter une demande crée un code d'invitation et envoie à la personne un lien d'inscription ;
- les demandes traitées sont effacées au bout de 90 jours (durée annoncée dans la politique de confidentialité).
"""
import re

import psycopg
from psycopg.rows import dict_row

from plico import accounts
from plico.errors import AppError

PROFILES = {"entreprise": "Entreprise qui répond aux appels d'offres",
            "acheteur": "Acheteur public ou privé",
            "autre": "Autre (cabinet, consultant…)"}
STATUSES = {"nouvelle": "À traiter", "invitee": "Invitée", "refusee": "Refusée"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


def _line(value: str) -> str:
    """Champ d'une ligne (nom, organisation, pays) : sans retour à la ligne ni caractère de contrôle,
    puisqu'il finit dans l'objet d'un e-mail (un saut de ligne y ajouterait des en-têtes)."""
    return " ".join(_CONTROL.sub(" ", value).split())


def create_request(connection: psycopg.Connection, name: str, email: str, organization: str, profile: str,
                   country: str, message: str, ip: str | None) -> dict | None:
    """Enregistre la demande ; None si une demande de cette adresse attend déjà (rien de nouveau)."""
    email = email.strip().lower()
    if not accounts.EMAIL_RE.match(email) or len(email) > 320:
        raise AppError("Adresse e-mail invalide.", 422)
    if profile not in PROFILES:
        raise AppError("Choisissez votre profil.", 422)
    name, organization, country = _line(name), _line(organization), _line(country)
    message = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", message)  # les retours à la ligne restent
    if len(name) < 2:
        raise AppError("Indiquez votre nom.", 422)
    with connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "INSERT INTO access_requests (name, email, organization, profile, country, message, ip) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING "
            "RETURNING id, name, email, organization, profile, country, message, created_at",
            (name, email, organization or None, profile, country or None,
             message.strip() or None, ip)).fetchone()
    connection.commit()
    return row


def list_requests(connection: psycopg.Connection) -> list[dict]:
    """À traiter d'abord (les plus anciennes en tête), puis les 100 dernières traitées."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "(SELECT r.*, u.id IS NOT NULL AS has_account FROM access_requests r "
            " LEFT JOIN users u ON lower(u.email) = r.email WHERE r.status = 'nouvelle' ORDER BY r.created_at LIMIT 500) "
            "UNION ALL "
            "(SELECT r.*, u.id IS NOT NULL AS has_account FROM access_requests r "
            " LEFT JOIN users u ON lower(u.email) = r.email WHERE r.status <> 'nouvelle' "
            " ORDER BY r.handled_at DESC LIMIT 100)").fetchall()


def _pending(connection: psycopg.Connection, request_id: int) -> dict:
    with connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute("SELECT * FROM access_requests WHERE id = %s", (request_id,)).fetchone()
    if row is None:
        raise AppError("Demande introuvable.", 404)
    if row["status"] != "nouvelle":
        raise AppError("Cette demande a déjà été traitée.", 409)
    return row


def invite(connection: psycopg.Connection, request_id: int, admin_id: int) -> tuple[dict, str]:
    """Crée le code d'invitation de la demande et la marque « invitée ». Renvoie (demande, code)."""
    request = _pending(connection, request_id)
    note = ", ".join(part for part in (request["name"], request["organization"]) if part)
    code, invitation = accounts.create_invitation(connection, admin_id, note)
    connection.execute("UPDATE access_requests SET status = 'invitee', handled_at = now(), invitation_id = %s "
                       "WHERE id = %s", (invitation["id"], request_id))
    connection.commit()
    return request, code


def decline(connection: psycopg.Connection, request_id: int) -> dict:
    request = _pending(connection, request_id)
    connection.execute("UPDATE access_requests SET status = 'refusee', handled_at = now() WHERE id = %s",
                       (request_id,))
    connection.commit()
    return request


def admin_email(request: dict) -> tuple[str, str]:
    """E-mail aux administrateurs : une nouvelle demande attend."""
    lines = [f"Nouvelle demande d'accès à Plico : {request['name']} <{request['email']}>", "",
             f"Profil : {PROFILES[request['profile']]}"]
    if request["organization"]:
        lines.append(f"Organisation : {request['organization']}")
    if request["country"]:
        lines.append(f"Pays : {request['country']}")
    if request["message"]:
        lines += ["", "Message :", request["message"]]
    lines += ["", "Pour répondre : Administration > Demandes d'accès."]
    return f"Plico : demande d'accès de {request['name']}", "\n".join(lines)


def invitation_email(request: dict, link: str, days: int) -> tuple[str, str]:
    """E-mail à la personne invitée : le lien d'inscription, avec le code déjà rempli."""
    body = (f"Bonjour {request['name']},\n\n"
            "Votre demande d'accès à Plico a été acceptée. Pour créer votre compte, ouvrez ce lien :\n\n"
            f"  {link}\n\n"
            f"Le lien est personnel, à usage unique, et valable {days} jours.\n\n"
            "Plico lit vos dossiers d'appels d'offres, en tire l'essentiel avec les sources, suit vos échéances "
            "et vous aide à préparer votre réponse.\n\n"
            "À bientôt,\nL'équipe Plico")
    return "Votre accès à Plico", body
