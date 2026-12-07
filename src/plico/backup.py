"""Sauvegarde de la base : un pg_dump rangé dans le stockage des sauvegardes, gardé BACKUP_KEEP_DAYS jours.

Sur Railway, un service planifié (cron) lance `python -m plico backup` chaque nuit puis s'arrête.
Les sauvegardes vont dans R2 : dans S3_BACKUP_BUCKET s'il est défini (conseillé : un bucket à part,
avec ses propres droits), sinon dans le bucket des fichiers, sous `_sauvegardes/`. En stockage
local, elles vont dans le dossier `backups/`.

Les fichiers eux-mêmes (PDF, pièces) sont déjà dans R2, hors du serveur : seule la base, qui vit
sur Railway, a besoin d'être copiée ailleurs.
"""
import logging
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from plico.config import Settings
from plico.errors import AppError
from plico.storage import LocalStorage, S3Storage, Storage, s3_client

log = logging.getLogger(__name__)
FOLDER = "db"
_STAMP = "%Y-%m-%d_%H%M"


def backup_storage(settings: Settings) -> Storage:
    if settings.storage_backend != "s3":
        return LocalStorage("backups")
    client = s3_client(settings.s3_endpoint_url, settings.s3_access_key_id, settings.s3_secret_access_key,
                       settings.s3_region)
    if settings.s3_backup_bucket:
        return S3Storage(client, settings.s3_backup_bucket)
    return S3Storage(client, settings.s3_bucket, prefix="_sauvegardes")


def pg_dump(database_url: str) -> bytes:
    """La base au format « custom » de pg_dump (compressé, restaurable avec pg_restore)."""
    with tempfile.TemporaryDirectory(prefix="plico-backup-") as folder:
        target = Path(folder) / "plico.dump"
        try:
            # L'adresse de la base (avec son mot de passe) est passée en argument, jamais écrite dans le journal.
            done = subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-privileges",
                                   f"--file={target}", f"--dbname={database_url}"],
                                  capture_output=True, text=True, timeout=3600)
        except FileNotFoundError as error:
            raise AppError("pg_dump est introuvable : installe le client PostgreSQL (il est dans l'image Docker).") from error
        if done.returncode != 0:
            raise AppError(f"pg_dump a échoué : {done.stderr.strip()[-500:]}")
        return target.read_bytes()


def prune(storage: Storage, keep_days: int, now: datetime) -> int:
    """Supprime les sauvegardes de plus de keep_days jours (lues dans leur nom). Renvoie leur nombre."""
    removed = 0
    for key in storage.list(FOLDER):
        name = Path(key).name
        try:
            made = datetime.strptime(name.removeprefix("plico-db-").removesuffix(".dump"), _STAMP)
        except ValueError:
            continue  # fichier qui n'est pas une sauvegarde de Plico : on n'y touche pas
        if made.replace(tzinfo=timezone.utc) < now - timedelta(days=keep_days):
            storage.delete(key)
            removed += 1
    return removed


def run_backup(settings: Settings, storage: Storage | None = None, now: datetime | None = None,
               dump=pg_dump) -> dict:
    now = now or datetime.now(timezone.utc)
    storage = storage or backup_storage(settings)
    data = dump(settings.database_url)
    key = f"{FOLDER}/plico-db-{now.astimezone(timezone.utc):{_STAMP}}.dump"
    storage.write(key, data)
    removed = prune(storage, settings.backup_keep_days, now)
    log.info("Sauvegarde %s (%s Ko) ; %s ancienne(s) supprimée(s)", key, len(data) // 1024, removed)
    return {"key": key, "size": len(data), "removed": removed}
