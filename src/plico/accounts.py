"""Comptes : inscription sur invitation, connexion, sessions, quotas, suppression du compte.

Choix de sécurité, tous expliqués ici :
- mot de passe : jamais stocké, seulement son haché scrypt avec un sel aléatoire (scrypt est lent
  et gourmand en mémoire exprès : deviner un mot de passe à partir du haché coûte très cher) ;
- session : un jeton aléatoire dans un cookie HttpOnly (illisible par le JavaScript de la page)
  et SameSite=Lax (non envoyé par les formulaires d'autres sites : protège des requêtes forgées) ;
  la base ne garde que le haché du jeton, une fuite de la base ne donne donc accès à aucun compte ;
- invitation : code à usage unique, montré une seule fois, haché lui aussi ;
- trop d'échecs de connexion pour un même e-mail : pause de quelques minutes ;
- les messages d'erreur ne disent pas si un e-mail a un compte ;
- mot de passe oublié : lien à usage unique, valable 1 heure, jeton haché en base.
"""
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from plico.errors import AppError

log = logging.getLogger(__name__)

SESSION_DAYS = 30
INVITATION_DAYS = 14
MIN_PASSWORD_CHARS = 10
SCRYPT = {"n": 2**14, "r": 8, "p": 1}  # recommandation OWASP pour scrypt
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_FAILURES, FAILURE_WINDOW_SECONDS = 5, 15 * 60
USAGE_KINDS = {"ia": "requêtes à l'IA", "pages": "pages importées"}
RESET_HOURS = 1  # durée de validité d'un lien « mot de passe oublié »
MAX_RESETS_PER_HOUR = 3


class AuthRequired(AppError):
    status = 401


class QuotaExceeded(AppError):
    status = 429


# --- Mots de passe et jetons ------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **SCRYPT)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), dklen=32,
                                   n=int(n), r=int(r), p=int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate.hex(), digest)  # comparaison en temps constant


# Haché d'un mot de passe quelconque : vérifier un e-mail inconnu prend le même temps qu'un connu,
# ce qui empêche de deviner quels e-mails ont un compte en chronométrant les réponses.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# Mots de passe parmi les plus essayés par les attaquants : refusés même s'ils sont assez longs.
COMMON_PASSWORDS = {
    "1234567890", "12345678910", "0123456789", "azertyuiop", "qwertyuiop", "motdepasse", "motdepasse1",
    "motdepasse123", "password1", "password12", "password123", "passw0rd123", "iloveyou12", "azerty1234",
    "qwerty1234", "1q2w3e4r5t", "aaaaaaaaaa", "1111111111", "0000000000", "soleil1234", "bonjour123",
    "plico12345", "admin12345", "administrateur", "changeme123", "welcome123", "bienvenue1", "bienvenue123",
}
MAX_PASSWORD_CHARS = 200


def validate_credentials(email: str, password: str) -> str:
    email = email.strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 320:
        raise AppError("Adresse e-mail invalide.", 422)
    if len(password) < MIN_PASSWORD_CHARS:
        raise AppError(f"Mot de passe trop court : {MIN_PASSWORD_CHARS} caractères au moins.", 422)
    if len(password) > MAX_PASSWORD_CHARS:
        raise AppError(f"Mot de passe trop long ({MAX_PASSWORD_CHARS} caractères au plus).", 422)
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or lowered == email.split("@")[0] or len(set(password)) < 4:
        raise AppError("Ce mot de passe est trop facile à deviner : choisissez-en un autre (une phrase, par exemple).", 422)
    return email


# --- Journal de sécurité --------------------------------------------------------------------

AUDIT_EVENTS = {
    "connexion": "Connexion", "connexion_refusee": "Connexion refusée", "inscription": "Inscription",
    "mot_de_passe_change": "Mot de passe changé", "mot_de_passe_reinitialise": "Mot de passe réinitialisé",
    "lien_reinitialisation": "Lien de réinitialisation demandé", "deconnexion_partout": "Déconnexion de tous les appareils",
    "session_fermee": "Session fermée", "compte_desactive": "Compte désactivé", "compte_reactive": "Compte réactivé",
    "compte_supprime": "Compte supprimé", "export_donnees": "Export des données", "invitation_creee": "Invitation créée",
    "cle_ia_ajoutee": "Clé d'IA ajoutée", "cle_ia_retiree": "Clé d'IA retirée",
    "double_auth_activee": "Double authentification activée", "double_auth_retiree": "Double authentification retirée",
    "code_secours_utilise": "Code de secours utilisé",
}


class SecondFactorRequired(AppError):
    """Mot de passe juste, mais le compte a la double authentification : il faut le code."""

    def __init__(self, message: str):
        super().__init__(message, 401)


def audit(connection: psycopg.Connection, event: str, user_id: int | None = None, actor_id: int | None = None,
          detail: str | None = None, ip: str | None = None) -> None:
    """Trace d'un événement de sécurité (jamais de mot de passe, de jeton ni de clé)."""
    connection.execute("INSERT INTO audit_log (user_id, actor_id, event, detail, ip) VALUES (%s, %s, %s, %s, %s)",
                       (user_id, actor_id, event, (detail or "")[:300] or None, (ip or "")[:64] or None))
    connection.commit()


def recent_audit(connection: psycopg.Connection, limit: int = 100, user_id: int | None = None) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT a.id, a.event, a.detail, a.ip, a.created_at, u.email AS user_email, x.email AS actor_email "
            "FROM audit_log a LEFT JOIN users u ON u.id = a.user_id LEFT JOIN users x ON x.id = a.actor_id "
            "WHERE %(user)s::bigint IS NULL OR a.user_id = %(user)s ORDER BY a.id DESC LIMIT %(limit)s",
            {"user": user_id, "limit": limit}).fetchall()


class RateLimiter:
    """Au plus `limit` requêtes par `window` secondes pour une même clé (adresse IP…), en mémoire.

    Réservé au frein général contre l'inondation de requêtes, vérifié à chaque requête : le garder en
    mémoire évite une écriture en base par clic. Avec plusieurs processus, chacun compte de son côté
    (la limite est multipliée d'autant), ce qui reste acceptable pour ce frein grossier. Les freins
    sensibles (connexion, inscription, mot de passe) sont partagés, dans la base : SharedRateLimiter."""

    def __init__(self, limit: int, window: float, message: str):
        self.limit, self.window, self.message = limit, window, message
        self.hits: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def check(self, key: str | None) -> None:
        if not key:
            return
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.hits.get(key, []) if now - t < self.window]
            if len(recent) >= self.limit:
                self.hits[key] = recent
                raise AppError(self.message, 429)
            recent.append(now)
            self.hits[key] = recent
            if len(self.hits) > 50_000:  # mémoire bornée : on oublie les plus anciens
                for old in list(self.hits)[:10_000]:
                    self.hits.pop(old, None)


# Fenêtre glissante approchée : la fenêtre est découpée en 15 tranches, et on additionne celles
# des `window` dernières secondes. Les compteurs sont dans la base : tous les processus du serveur
# les partagent, et un redémarrage ne les remet pas à zéro.
_BUCKETS_PER_WINDOW = 15


def _key_hash(scope: str, key: str) -> str:
    """La clé (adresse IP, e-mail) n'est jamais gardée en clair."""
    return hashlib.sha256(f"{scope}:{key}".encode()).hexdigest()


def _count(connection: psycopg.Connection, scope: str, key_hash: str, window: float) -> int:
    step = max(1, int(window // _BUCKETS_PER_WINDOW))
    return connection.execute(
        "SELECT coalesce(sum(hits), 0) FROM rate_limits WHERE scope = %s AND key_hash = %s "
        "AND bucket > floor(extract(epoch FROM now()) / %s)::bigint - %s",
        (scope, key_hash, step, _BUCKETS_PER_WINDOW)).fetchone()[0]


def _hit(connection: psycopg.Connection, scope: str, key_hash: str, window: float) -> None:
    step = max(1, int(window // _BUCKETS_PER_WINDOW))
    connection.execute(
        "INSERT INTO rate_limits (scope, key_hash, bucket, expires_at) "
        "VALUES (%s, %s, floor(extract(epoch FROM now()) / %s)::bigint, now() + make_interval(secs => %s)) "
        "ON CONFLICT (scope, key_hash, bucket) DO UPDATE SET hits = rate_limits.hits + 1",
        (scope, key_hash, step, window + step))


class SharedRateLimiter:
    """Au plus `limit` essais par `window` secondes pour une même clé, compté dans la base."""

    def __init__(self, scope: str, limit: int, window: float, message: str):
        self.scope, self.limit, self.window, self.message = scope, limit, window, message

    def check(self, connection: psycopg.Connection, key: str | None) -> None:
        if not key:
            return
        key_hash = _key_hash(self.scope, key)
        if _count(connection, self.scope, key_hash, self.window) >= self.limit:
            raise AppError(self.message, 429)
        _hit(connection, self.scope, key_hash, self.window)
        connection.commit()  # compté même si la suite de la requête échoue (mauvais mot de passe…)


# --- Utilisateurs ---------------------------------------------------------------------------

_USER_COLUMNS = ("id, email, is_admin, created_at, last_login_at, email_reminders, "
                 "llm_provider, llm_model, llm_key_encrypted IS NOT NULL AS has_own_key, llm_key_last4, "
                 "disabled_at, terms_accepted_at, totp_enabled_at IS NOT NULL AS totp_enabled")


def count_users(connection: psycopg.Connection) -> int:
    return connection.execute("SELECT count(*) FROM users").fetchone()[0]


def get_user(connection: psycopg.Connection, user_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s", (user_id,)).fetchone()


def find_user(connection: psycopg.Connection, email: str) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE lower(email) = lower(%s)",
                              (email.strip(),)).fetchone()


def create_user(connection: psycopg.Connection, email: str, password: str, is_admin: bool = False) -> dict:
    email = validate_credentials(email, password)
    try:
        with connection.cursor(row_factory=dict_row) as cursor:
            user = cursor.execute(
                f"INSERT INTO users (email, password_hash, is_admin) VALUES (%s, %s, %s) RETURNING {_USER_COLUMNS}",
                (email, hash_password(password), is_admin)).fetchone()
    except psycopg.errors.UniqueViolation as error:
        connection.rollback()
        raise AppError("Un compte existe déjà avec cette adresse : connectez-vous.", 409) from error
    connection.commit()
    return user


def claim_orphans(connection: psycopg.Connection, user_id: int) -> int:
    """Le premier administrateur reprend les projets et le profil d'avant les comptes."""
    claimed = connection.execute("UPDATE projects SET owner_id = %s WHERE owner_id IS NULL",
                                 (user_id,)).rowcount
    connection.execute(
        "INSERT INTO profiles (user_id, name, signatory, description) "
        "SELECT %s, name, signatory, description FROM company_profile WHERE id = 1 "
        "ON CONFLICT (user_id) DO NOTHING", (user_id,))
    connection.execute("DELETE FROM company_profile")
    connection.commit()
    return claimed


# --- Connexion ------------------------------------------------------------------------------

class LoginThrottle:
    """Après 5 échecs pour un même e-mail en 15 minutes, on refuse pendant 15 minutes.

    Compté dans la base : partagé par tous les processus du serveur, et un redémarrage ne remet
    pas le compteur à zéro."""

    scope = "echecs_connexion"

    def check(self, connection: psycopg.Connection, email: str) -> None:
        if _count(connection, self.scope, _key_hash(self.scope, email), FAILURE_WINDOW_SECONDS) >= MAX_FAILURES:
            raise AppError("Trop de tentatives de connexion : réessayez dans 15 minutes.", 429)

    def fail(self, connection: psycopg.Connection, email: str) -> None:
        _hit(connection, self.scope, _key_hash(self.scope, email), FAILURE_WINDOW_SECONDS)
        connection.commit()  # gardé même si la requête se termine en erreur

    def success(self, connection: psycopg.Connection, email: str) -> None:
        connection.execute("DELETE FROM rate_limits WHERE scope = %s AND key_hash = %s",
                           (self.scope, _key_hash(self.scope, email)))


def authenticate(connection: psycopg.Connection, email: str, password: str, throttle: LoginThrottle,
                 ip: str | None = None, code: str | None = None, settings=None) -> dict:
    """code : celui de l'application d'authentification (ou un code de secours), si le compte a la
    double authentification ; settings : pour déchiffrer son secret."""
    email = email.strip().lower()[:320]
    throttle.check(connection, email)
    row = connection.execute("SELECT id, password_hash, disabled_at, totp_enabled_at IS NOT NULL FROM users "
                             "WHERE lower(email) = %s", (email,)).fetchone()
    if not check_password(password[:MAX_PASSWORD_CHARS], row[1] if row else _DUMMY_HASH) or row is None:
        throttle.fail(connection, email)
        if row:
            audit(connection, "connexion_refusee", row[0], detail="mot de passe incorrect", ip=ip)
        raise AppError("E-mail ou mot de passe incorrect.", 401)  # sans dire lequel des deux
    if row[2] is not None:  # désactivé par l'administrateur : seulement après le bon mot de passe
        audit(connection, "connexion_refusee", row[0], detail="compte désactivé", ip=ip)
        raise AppError("Ce compte est désactivé. Contactez l'administrateur de Plico.", 403)
    if row[3]:  # double authentification : le mot de passe ne suffit pas
        from plico import twofactor

        if not (code or "").strip():
            raise SecondFactorRequired("Saisissez le code à 6 chiffres de votre application d'authentification.")
        method = twofactor.check(connection, settings, row[0], code)
        if method is None:
            throttle.fail(connection, email)  # compté comme un mauvais mot de passe : 5 essais, puis 15 min
            audit(connection, "connexion_refusee", row[0], detail="code de vérification incorrect", ip=ip)
            raise SecondFactorRequired("Code incorrect ou déjà utilisé : saisissez le code affiché en ce moment.")
        if method == "secours":
            audit(connection, "code_secours_utilise", row[0], ip=ip)
    throttle.success(connection, email)
    connection.execute("UPDATE users SET last_login_at = now() WHERE id = %s", (row[0],))
    connection.commit()
    audit(connection, "connexion", row[0], ip=ip)
    return get_user(connection, row[0])


def open_session(connection: psycopg.Connection, user_id: int, user_agent: str | None = None,
                 ip: str | None = None) -> str:
    """Nouveau jeton de session (un nouveau à chaque connexion) ; renvoyé une seule fois, pour le cookie."""
    token = secrets.token_urlsafe(32)
    connection.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at, user_agent, ip) VALUES (%s, %s, %s, %s, %s)",
        (_token_hash(token), user_id, datetime.now().astimezone() + timedelta(days=SESSION_DAYS),
         (user_agent or "")[:300] or None, (ip or "")[:64] or None))
    connection.execute("DELETE FROM sessions WHERE expires_at < now()")  # ménage des sessions expirées
    connection.commit()
    return token


def session_user(connection: psycopg.Connection, token: str | None) -> dict | None:
    if not token:
        return None
    with connection.cursor(row_factory=dict_row) as cursor:
        user = cursor.execute(
            f"SELECT {', '.join('u.' + c for c in _USER_COLUMNS.split(', '))}, s.id AS session_id FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = %s AND s.expires_at > now() "
            "AND u.disabled_at IS NULL", (_token_hash(token),)).fetchone()
    if user:  # dernière activité, notée au plus toutes les 5 minutes
        connection.execute("UPDATE sessions SET last_seen_at = now() WHERE id = %s "
                           "AND last_seen_at < now() - interval '5 minutes'", (user["session_id"],))
        connection.commit()
    return user


def list_sessions(connection: psycopg.Connection, user_id: int) -> list[dict]:
    """Les appareils où le compte est ouvert (sans jamais renvoyer de jeton)."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("SELECT id, created_at, last_seen_at, user_agent, ip FROM sessions "
                              "WHERE user_id = %s AND expires_at > now() ORDER BY last_seen_at DESC",
                              (user_id,)).fetchall()


def revoke_session(connection: psycopg.Connection, user_id: int, session_id: int) -> bool:
    deleted = connection.execute("DELETE FROM sessions WHERE id = %s AND user_id = %s",
                                 (session_id, user_id)).rowcount
    connection.commit()
    return deleted > 0


def revoke_other_sessions(connection: psycopg.Connection, user_id: int, keep_session_id: int | None) -> int:
    deleted = connection.execute("DELETE FROM sessions WHERE user_id = %s AND id IS DISTINCT FROM %s",
                                 (user_id, keep_session_id)).rowcount
    connection.commit()
    return deleted


def close_session(connection: psycopg.Connection, token: str | None) -> None:
    if token:
        connection.execute("DELETE FROM sessions WHERE token_hash = %s", (_token_hash(token),))
        connection.commit()


def change_password(connection: psycopg.Connection, user_id: int, current: str, new: str,
                    keep_token: str | None = None) -> None:
    stored = connection.execute("SELECT email, password_hash FROM users WHERE id = %s", (user_id,)).fetchone()
    if stored is None or not check_password(current, stored[1]):
        raise AppError("Mot de passe actuel incorrect.", 403)
    validate_credentials(stored[0], new)
    connection.execute("UPDATE users SET password_hash = %s WHERE id = %s", (hash_password(new), user_id))
    # Les autres appareils sont déconnectés : utile si le mot de passe avait fuité.
    connection.execute("DELETE FROM sessions WHERE user_id = %s AND token_hash <> %s",
                       (user_id, _token_hash(keep_token or "")))
    connection.commit()


# --- Mot de passe oublié ----------------------------------------------------------------------

def request_password_reset(connection: psycopg.Connection, email: str) -> tuple[dict, str] | None:
    """Jeton de réinitialisation pour cet e-mail, ou None (pas de compte, ou trop de demandes).

    L'appelant répond la même chose dans tous les cas : on ne révèle pas qui a un compte.
    Un nouveau lien annule les précédents, encore valables."""
    user = find_user(connection, email)
    if user is None:
        return None
    recent = connection.execute(
        "SELECT count(*) FROM password_resets WHERE user_id = %s AND created_at > now() - interval '1 hour'",
        (user["id"],)).fetchone()[0]
    if recent >= MAX_RESETS_PER_HOUR:
        log.warning("Trop de demandes de réinitialisation pour le compte %s", user["id"])
        return None
    token = secrets.token_urlsafe(32)
    connection.execute("UPDATE password_resets SET used_at = now() WHERE user_id = %s AND used_at IS NULL",
                       (user["id"],))
    connection.execute("INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                       (_token_hash(token), user["id"], datetime.now().astimezone() + timedelta(hours=RESET_HOURS)))
    connection.commit()
    return user, token


def reset_password(connection: psycopg.Connection, token: str, new_password: str) -> dict:
    """Nouveau mot de passe avec un lien valide : le lien est consommé, et TOUS les appareils sont
    déconnectés (si quelqu'un d'autre était connecté au compte, il ne l'est plus)."""
    invalid = AppError("Ce lien n'est plus valable (déjà utilisé, remplacé ou expiré) : demande-en un nouveau.", 400)
    with connection.transaction():
        row = connection.execute(
            "SELECT user_id FROM password_resets WHERE token_hash = %s AND used_at IS NULL AND expires_at > now() "
            "FOR UPDATE", (_token_hash(token.strip()),)).fetchone()
        if row is None:
            raise invalid
        email, disabled_at = connection.execute("SELECT email, disabled_at FROM users WHERE id = %s",
                                                (row[0],)).fetchone()
        if disabled_at:  # rien n'est changé, et le lien reste utilisable si le compte est réactivé
            raise AppError("Ce compte est désactivé. Contactez l'administrateur de Plico.", 403)
        validate_credentials(email, new_password)
        connection.execute("UPDATE users SET password_hash = %s WHERE id = %s", (hash_password(new_password), row[0]))
        connection.execute("UPDATE password_resets SET used_at = now() WHERE token_hash = %s", (_token_hash(token.strip()),))
        connection.execute("DELETE FROM sessions WHERE user_id = %s", (row[0],))
    connection.commit()
    return get_user(connection, row[0])


def reset_email(link: str) -> tuple[str, str]:
    return ("Plico : choisir un nouveau mot de passe", "\n".join([
        "Bonjour,", "",
        "Une demande de nouveau mot de passe a été faite pour votre compte Plico.",
        "Pour en choisir un, ouvrez ce lien (valable 1 heure, une seule fois) :", "",
        link, "",
        "Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail : votre mot de passe actuel",
        "reste valable.", "", "L'équipe Plico"]))


def delete_account(connection: psycopg.Connection, user_id: int, password: str, storage) -> int:
    """Supprime le compte et TOUT ce qui lui appartient : projets, documents, fichiers, conversations…"""
    stored = connection.execute("SELECT password_hash FROM users WHERE id = %s", (user_id,)).fetchone()
    if stored is None or not check_password(password, stored[0]):
        raise AppError("Mot de passe incorrect : le compte n'a pas été supprimé.", 403)
    project_ids = [r[0] for r in connection.execute("SELECT id FROM projects WHERE owner_id = %s", (user_id,))]
    connection.execute("DELETE FROM users WHERE id = %s", (user_id,))  # le reste suit (ON DELETE CASCADE)
    connection.commit()
    for project_id in project_ids:  # les PDF, hors de la base
        storage.delete_prefix(str(project_id))
    storage.delete_prefix(f"_entreprises/{user_id}")  # « Mes pièces »
    return len(project_ids)


# --- Invitations ----------------------------------------------------------------------------

def create_invitation(connection: psycopg.Connection, created_by: int | None, note: str = "",
                      days: int = INVITATION_DAYS) -> tuple[str, dict]:
    """Code lisible (« PLICO-7K3M-Q9TD-XA2P ») ; seul son haché est gardé : il n'est montré qu'ici."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sans 0/O ni 1/I/L, faciles à confondre
    code = "PLICO-" + "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
    with connection.cursor(row_factory=dict_row) as cursor:
        invitation = cursor.execute(
            "INSERT INTO invitations (code_hash, note, created_by, expires_at) VALUES (%s, %s, %s, %s) "
            "RETURNING id, note, created_at, expires_at, used_at",
            (_token_hash(code), note.strip()[:200] or None, created_by,
             datetime.now().astimezone() + timedelta(days=days))).fetchone()
    connection.commit()
    return code, invitation


def list_invitations(connection: psycopg.Connection) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT i.id, i.note, i.created_at, i.expires_at, i.used_at, u.email AS used_by_email "
            "FROM invitations i LEFT JOIN users u ON u.id = i.used_by ORDER BY i.id DESC").fetchall()


def revoke_invitation(connection: psycopg.Connection, invitation_id: int) -> bool:
    deleted = connection.execute("DELETE FROM invitations WHERE id = %s AND used_at IS NULL",
                                 (invitation_id,)).rowcount
    connection.commit()
    return deleted > 0


def sign_up(connection: psycopg.Connection, email: str, password: str, code: str, accept_terms: bool = True) -> dict:
    """Inscription : le code d'invitation est consommé dans la même transaction que la création."""
    validate_credentials(email, password)
    if not accept_terms:
        raise AppError("Acceptez les conditions d'utilisation et la politique de confidentialité pour créer votre compte.", 422)
    invalid = AppError("Code d'invitation invalide, déjà utilisé ou expiré.", 403)
    with connection.transaction():
        row = connection.execute(
            "SELECT id FROM invitations WHERE code_hash = %s AND used_at IS NULL AND expires_at > now() FOR UPDATE",
            (_token_hash(code.strip().upper()),)).fetchone()
        if row is None:
            raise invalid
        if find_user(connection, email):
            raise AppError("Un compte existe déjà avec cette adresse : connectez-vous.", 409)
        with connection.cursor(row_factory=dict_row) as cursor:
            user = cursor.execute(
                f"INSERT INTO users (email, password_hash, terms_accepted_at) VALUES (%s, %s, now()) "
                f"RETURNING {_USER_COLUMNS}", (email.strip().lower(), hash_password(password))).fetchone()
        connection.execute("UPDATE invitations SET used_by = %s, used_at = now() WHERE id = %s", (user["id"], row[0]))
    connection.commit()
    return user


# --- Quotas ----------------------------------------------------------------------------------

def _today_start() -> datetime:
    return datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


def usage_today(connection: psycopg.Connection, user_id: int) -> dict[str, int]:
    rows = connection.execute(
        "SELECT kind, coalesce(sum(units), 0) FROM usage_events WHERE user_id = %s AND created_at >= %s "
        "GROUP BY kind", (user_id, _today_start())).fetchall()
    return {kind: 0 for kind in USAGE_KINDS} | {kind: int(total) for kind, total in rows}


def total_pages(connection: psycopg.Connection, user_id: int) -> int:
    return connection.execute(
        "SELECT coalesce(sum(d.page_count), 0) FROM documents d JOIN projects p ON p.id = d.project_id "
        "WHERE p.owner_id = %s", (user_id,)).fetchone()[0]


def check_quota(connection: psycopg.Connection, user: dict, kind: str, units: int, limits: dict) -> None:
    """Refuse (429) une action qui dépasserait le quota du jour. Les administrateurs n'en ont pas."""
    if user.get("is_admin"):
        return
    used = usage_today(connection, user["id"])[kind]
    if used + units > limits[kind]:
        raise QuotaExceeded(
            f"Quota du jour atteint : {limits[kind]} {USAGE_KINDS[kind]} par jour"
            + (f" (déjà {used})" if used else "") + ". Il se renouvelle à minuit.")
    if kind == "pages" and total_pages(connection, user["id"]) + units > limits["pages_total"]:
        raise QuotaExceeded(f"Espace plein : {limits['pages_total']} pages au total par compte. "
                            "Supprime d'anciens documents ou projets pour en ajouter.")


def record_usage(connection: psycopg.Connection, user_id: int, kind: str, units: int = 1) -> None:
    connection.execute("INSERT INTO usage_events (user_id, kind, units) VALUES (%s, %s, %s)",
                       (user_id, kind, units))
    connection.commit()


# --- Administration des comptes -----------------------------------------------------------------

def list_users(connection: psycopg.Connection) -> list[dict]:
    """Les comptes, avec leur activité (jamais le contenu de leurs projets : confidentialité)."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """SELECT u.id, u.email, u.is_admin, u.created_at, u.last_login_at, u.disabled_at,
                      u.llm_key_encrypted IS NOT NULL AS has_own_key, u.totp_enabled_at IS NOT NULL AS totp_enabled,
                      (SELECT count(*) FROM projects p WHERE p.owner_id = u.id) AS projects,
                      (SELECT coalesce(sum(d.page_count), 0) FROM documents d JOIN projects p ON p.id = d.project_id
                       WHERE p.owner_id = u.id) AS pages,
                      (SELECT coalesce(sum(e.units), 0) FROM usage_events e WHERE e.user_id = u.id AND e.kind = 'ia'
                       AND e.created_at >= date_trunc('day', now())) AS ia_today,
                      (SELECT count(*) FROM sessions s WHERE s.user_id = u.id AND s.expires_at > now()) AS sessions
               FROM users u ORDER BY u.created_at""").fetchall()


def set_disabled(connection: psycopg.Connection, user_id: int, disabled: bool, actor: dict, ip: str | None = None) -> dict:
    """Désactive (toutes ses sessions fermées, plus de connexion possible) ou réactive un compte."""
    if user_id == actor["id"]:
        raise AppError("Vous ne pouvez pas désactiver votre propre compte.", 422)
    target = get_user(connection, user_id)
    if target is None:
        raise AppError("Compte introuvable.", 404)
    connection.execute("UPDATE users SET disabled_at = CASE WHEN %s THEN now() END WHERE id = %s", (disabled, user_id))
    if disabled:
        connection.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
    connection.commit()
    audit(connection, "compte_desactive" if disabled else "compte_reactive", user_id, actor["id"], ip=ip)
    return get_user(connection, user_id)


# --- Export des données d'un compte (droit d'accès et de portabilité) -----------------------------

def export_account(connection: psycopg.Connection, user_id: int, storage) -> bytes:
    """Tout ce que Plico garde d'un compte, en ZIP : données en JSON, et les fichiers déposés."""
    import io
    import json
    import zipfile

    def rows(sql: str, *params) -> list[dict]:
        with connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(sql, params).fetchall()

    projects = rows("SELECT * FROM projects WHERE owner_id = %s ORDER BY id", user_id)
    ids = [p["id"] for p in projects]
    data = {
        "compte": rows("SELECT id, email, is_admin, created_at, last_login_at, terms_accepted_at, email_reminders, "
                       "llm_provider, llm_model FROM users WHERE id = %s", user_id),
        "mon_entreprise": rows("SELECT name, signatory, description, watch_enabled, watch_countries, watch_keywords, "
                               "watch_email FROM profiles WHERE user_id = %s", user_id),
        "projets": projects,
        "documents": rows("SELECT id, project_id, filename, page_count, created_at FROM documents "
                          "WHERE project_id = ANY(%s)", ids),
        "conversations": rows("SELECT c.id, c.project_id, c.title, m.role, m.content, m.created_at FROM conversations c "
                              "JOIN messages m ON m.conversation_id = c.id WHERE c.project_id = ANY(%s) ORDER BY m.id", ids),
        "fiches": rows("SELECT project_id, fields, generated_at FROM fiches WHERE project_id = ANY(%s)", ids),
        "suivi": rows("SELECT * FROM tasks WHERE project_id = ANY(%s) ORDER BY id", ids),
        "propositions": rows("SELECT id, project_id, kind, title, items, status, outcome, created_at, decided_at "
                             "FROM proposals WHERE project_id = ANY(%s)", ids),
        "documents_rediges": rows("SELECT * FROM drafts WHERE project_id = ANY(%s)", ids),
        "mes_pieces": rows("SELECT id, kind, label, filename, issued_on, expires_on, created_at FROM company_documents "
                           "WHERE user_id = %s", user_id),
        "veille": rows("SELECT n.title, n.source, n.url, n.deadline, m.score, m.reasons, m.blockers, m.created_at "
                       "FROM notice_matches m JOIN notices n ON n.id = m.notice_id WHERE m.user_id = %s", user_id),
        "consommation": rows("SELECT kind, units, created_at FROM usage_events WHERE user_id = %s ORDER BY id", user_id),
        "journal_de_securite": rows("SELECT event, detail, ip, created_at FROM audit_log WHERE user_id = %s "
                                    "ORDER BY id", user_id),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("LISEZMOI.txt", "Export de vos données Plico : donnees.json (tout ce que Plico garde de votre "
                         "compte), puis les fichiers que vous avez déposés.\n")
        archive.writestr("donnees.json", json.dumps(data, ensure_ascii=False, indent=2, default=str))
        for project_id in ids:  # les PDF du projet (pas les envois en attente ni les pièces jointes)
            for key in storage.list(str(project_id)):
                name = key.split("/", 1)[1]
                if "/" not in name and name.lower().endswith(".pdf"):
                    archive.writestr(f"projets/{project_id}/{name}", storage.read(key))
        for document in data["mes_pieces"]:
            stored = rows("SELECT stored_name FROM company_documents WHERE id = %s", document["id"])[0]["stored_name"]
            key = f"_entreprises/{user_id}/{stored}"
            if storage.exists(key):
                archive.writestr(f"mes_pieces/{document['id']}-{Path(document['filename']).name}", storage.read(key))
    return buffer.getvalue()
