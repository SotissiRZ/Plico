"""Double authentification : un code à 6 chiffres, renouvelé toutes les 30 secondes, en plus du mot de passe.

Le code vient d'une application d'authentification sur le téléphone (Google Authenticator,
Microsoft Authenticator, Aegis, 1Password…). Le principe (TOTP, RFC 6238) :
- à l'activation, Plico et l'application partagent un secret (le QR code) ;
- toutes les 30 secondes, chacun calcule le code HMAC-SHA1(secret, numéro de la tranche de 30 s),
  réduit à 6 chiffres. Si les deux codes concordent, c'est bien le téléphone de la personne.

Un mot de passe volé (fuite, hameçonnage) ne suffit donc plus. Obligatoire pour les
administrateurs (PLICO_ADMIN_2FA, actif par défaut), facultatif pour les autres comptes.

Précautions :
- le secret est chiffré en base avec PLICO_SECRET_KEY, comme les clés d'IA ;
- un même code ne sert qu'une fois (on retient la dernière tranche utilisée) : un code intercepté
  ne peut pas être rejoué dans les 30 secondes ;
- un décalage d'horloge d'une tranche (30 s) est toléré, dans les deux sens ;
- 8 codes de secours à usage unique, si le téléphone est perdu (gardés hachés, montrés une seule fois) ;
- en dernier recours, quelqu'un qui a accès au serveur peut retirer la double authentification
  d'un compte (python -m plico disable-2fa e-mail).
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse

import psycopg
import segno

from plico.config import Settings
from plico.errors import AppError
from plico.keys import _cipher

ISSUER = "Plico"
STEP_SECONDS = 30
DIGITS = 6
DRIFT_STEPS = 1  # tolérance d'horloge : la tranche d'avant et celle d'après
RECOVERY_CODES = 8
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sans 0/o, 1/l/i : rien à confondre en recopiant


# --- Le calcul des codes (RFC 4226 et 6238), sans bibliothèque ----------------------------------

def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()  # 160 bits, la taille recommandée


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F  # « troncature dynamique » : 4 octets choisis par le dernier
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def matching_step(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """La tranche dont le code concorde (jamais une tranche déjà utilisée), sinon None."""
    code = "".join(code.split())
    if len(code) != DIGITS or not code.isdigit():
        return None
    step = current_step(now)
    for candidate in range(step - DRIFT_STEPS, step + DRIFT_STEPS + 1):
        if (last_step is None or candidate > last_step) and hmac.compare_digest(code_at(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret: str, email: str) -> str:
    """L'adresse que l'application lit dans le QR code."""
    label = urllib.parse.quote(f"{ISSUER}:{email}")
    query = urllib.parse.urlencode({"secret": secret, "issuer": ISSUER, "digits": DIGITS, "period": STEP_SECONDS})
    return f"otpauth://totp/{label}?{query}"


def qr_code(uri: str) -> str:
    """Le QR code, en image SVG intégrée (data:) : rien n'est envoyé à un service extérieur."""
    return segno.make(uri, error="m").svg_data_uri(scale=5, border=2)


def _recovery_hash(code: str) -> str:
    return hashlib.sha256(code.strip().lower().replace(" ", "").encode()).hexdigest()


def _new_recovery_code() -> str:
    raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))  # 49 bits
    return f"{raw[:5]}-{raw[5:]}"


# --- Le compte -------------------------------------------------------------------------------

def _secret(connection: psycopg.Connection, settings: Settings, user_id: int) -> tuple[str | None, bool, int | None]:
    row = connection.execute("SELECT totp_secret_encrypted, totp_enabled_at IS NOT NULL, totp_last_step "
                             "FROM users WHERE id = %s", (user_id,)).fetchone()
    if row is None or row[0] is None:
        return None, False, None
    return _cipher(settings).decrypt(row[0].encode()).decode(), row[1], row[2]


def start(connection: psycopg.Connection, settings: Settings, user: dict) -> dict:
    """Nouveau secret, pas encore actif : il le devient quand un premier code est confirmé."""
    if user.get("totp_enabled"):
        raise AppError("La double authentification est déjà active sur ce compte.", 409)
    cipher = _cipher(settings)  # sans PLICO_SECRET_KEY : refus clair, jamais de secret en clair
    secret = new_secret()
    connection.execute("UPDATE users SET totp_secret_encrypted = %s, totp_enabled_at = NULL, totp_last_step = NULL "
                       "WHERE id = %s", (cipher.encrypt(secret.encode()).decode(), user["id"]))
    connection.commit()
    uri = provisioning_uri(secret, user["email"])
    return {"secret": secret, "uri": uri, "qr": qr_code(uri)}


def confirm(connection: psycopg.Connection, settings: Settings, user: dict, code: str) -> list[str]:
    """Premier code juste : la double authentification est active. Renvoie les codes de secours."""
    secret, enabled, last_step = _secret(connection, settings, user["id"])
    if secret is None or enabled:
        raise AppError("Commencez par « Activer » pour obtenir un nouveau QR code.", 409)
    step = matching_step(secret, code, last_step)
    if step is None:
        raise AppError("Code incorrect. Vérifiez que l'heure du téléphone est à l'heure automatique, "
                       "puis saisissez le code affiché en ce moment.", 400)
    connection.execute("UPDATE users SET totp_enabled_at = now(), totp_last_step = %s WHERE id = %s",
                       (step, user["id"]))
    return _replace_recovery_codes(connection, user["id"])


def _replace_recovery_codes(connection: psycopg.Connection, user_id: int) -> list[str]:
    codes = [_new_recovery_code() for _ in range(RECOVERY_CODES)]
    connection.execute("DELETE FROM recovery_codes WHERE user_id = %s", (user_id,))
    with connection.cursor() as cursor:
        cursor.executemany("INSERT INTO recovery_codes (user_id, code_hash) VALUES (%s, %s)",
                           [(user_id, _recovery_hash(code)) for code in codes])
    connection.commit()
    return codes


def check(connection: psycopg.Connection, settings: Settings, user_id: int, code: str) -> str | None:
    """Code de l'application ou code de secours : « application », « secours » ou None (refusé).
    Chaque code ne sert qu'une fois."""
    secret, enabled, last_step = _secret(connection, settings, user_id)
    if secret is None or not enabled:
        return None
    step = matching_step(secret, code, last_step)
    if step is not None:
        connection.execute("UPDATE users SET totp_last_step = %s WHERE id = %s", (step, user_id))
        connection.commit()
        return "application"
    used = connection.execute(
        "UPDATE recovery_codes SET used_at = now() WHERE user_id = %s AND code_hash = %s AND used_at IS NULL "
        "RETURNING id", (user_id, _recovery_hash(code))).fetchone()
    connection.commit()
    return "secours" if used else None


def recovery_codes_left(connection: psycopg.Connection, user_id: int) -> int:
    return connection.execute("SELECT count(*) FROM recovery_codes WHERE user_id = %s AND used_at IS NULL",
                              (user_id,)).fetchone()[0]


def disable(connection: psycopg.Connection, user_id: int) -> None:
    connection.execute("UPDATE users SET totp_secret_encrypted = NULL, totp_enabled_at = NULL, "
                       "totp_last_step = NULL WHERE id = %s", (user_id,))
    connection.execute("DELETE FROM recovery_codes WHERE user_id = %s", (user_id,))
    connection.commit()
