"""Stockage des fichiers : PDF des projets, « Mes pièces », pièces jointes du dossier, sauvegardes.

Deux emplacements possibles, avec les mêmes opérations :
- LocalStorage : un dossier sur le disque (développement, serveur avec Docker Compose) ;
- S3Storage : un stockage objet compatible S3, comme Cloudflare R2. C'est le choix pour Railway,
  où un disque ne se partage pas entre l'application et le worker, et où les fichiers doivent
  survivre au remplacement d'un conteneur.

Le reste du code ne manipule que des clés (« 12/rc.pdf », « _entreprises/3/ab12.pdf ») : il ne
sait pas où vivent les fichiers. Les clés reprennent la disposition du disque, donc un dossier
local se recopie tel quel dans un bucket.

Le traitement des PDF (lecture, OCR) se fait toujours sur un fichier local : `local_file` en donne
un, le vrai fichier sur le disque, ou une copie temporaire téléchargée depuis le bucket.
"""
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from plico.errors import ServiceUnavailable

CHUNK = 1024 * 1024


def _check_key(key: str) -> str:
    """Une clé reste dans le stockage : pas de chemin absolu, pas de « .. »."""
    parts = key.split("/")
    if "\\" in key or any(part in ("", ".", "..") for part in parts) or (os.name == "nt" and ":" in key):
        raise ValueError(f"Clé de fichier invalide : {key!r}")  # « : » : changement de lecteur sous Windows
    return key


class LocalStorage:
    """Un dossier sur le disque. Les clés sont des chemins relatifs à ce dossier."""

    kind = "local"

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        return self.root / _check_key(key)

    def write(self, key: str, data: bytes) -> None:
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{uuid.uuid4().hex}.tmp")
        temporary.write_bytes(data)
        os.replace(temporary, target)  # jamais de fichier à moitié écrit sous son vrai nom

    def read(self, key: str) -> bytes:
        return self.path(key).read_bytes()  # FileNotFoundError s'il n'existe pas

    def exists(self, key: str) -> bool:
        return self.path(key).is_file()

    def size(self, key: str) -> int | None:
        path = self.path(key)
        return path.stat().st_size if path.is_file() else None

    def iter_bytes(self, key: str) -> Iterator[bytes]:
        with self.path(key).open("rb") as file:
            while block := file.read(CHUNK):
                yield block

    def delete(self, key: str) -> None:
        self.path(key).unlink(missing_ok=True)

    def delete_prefix(self, prefix: str) -> None:
        """Supprime tout ce qui est rangé sous « prefix/ » (un projet, les pièces d'un compte…)."""
        shutil.rmtree(self.path(prefix.rstrip("/")), ignore_errors=True)

    def list(self, prefix: str) -> list[str]:
        """Clés sous « prefix/ », dans tous les sous-dossiers, triées."""
        folder = self.path(prefix.rstrip("/"))
        if not folder.is_dir():
            return []
        return sorted(p.relative_to(self.root).as_posix() for p in folder.rglob("*") if p.is_file())

    def move(self, source: str, target: str) -> None:
        destination = self.path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.path(source), destination)

    @contextmanager
    def local_file(self, key: str) -> Iterator[Path]:
        yield self.path(key)


class S3Storage:
    """Un bucket compatible S3 (Cloudflare R2, AWS S3, MinIO…).

    `client` est un client boto3 (ou un faux client dans les tests). Les erreurs de réseau ou
    du service deviennent ServiceUnavailable : l'utilisateur voit « réessaie plus tard », et une
    tâche du worker est relancée une minute après."""

    kind = "s3"

    def __init__(self, client, bucket: str, prefix: str = ""):
        self.client, self.bucket = client, bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""

    def _key(self, key: str) -> str:
        return self.prefix + _check_key(key)

    @contextmanager
    def _errors(self):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            yield
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise FileNotFoundError(code) from error
            raise ServiceUnavailable("Le stockage des fichiers ne répond pas : réessayez dans quelques minutes.") from error
        except BotoCoreError as error:
            raise ServiceUnavailable("Le stockage des fichiers ne répond pas : réessayez dans quelques minutes.") from error

    def write(self, key: str, data: bytes) -> None:
        with self._errors():
            self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data)

    def read(self, key: str) -> bytes:
        with self._errors():
            return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> int | None:
        try:
            with self._errors():
                return self.client.head_object(Bucket=self.bucket, Key=self._key(key))["ContentLength"]
        except FileNotFoundError:
            return None

    def iter_bytes(self, key: str) -> Iterator[bytes]:
        with self._errors():
            body = self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"]
        try:
            while block := body.read(CHUNK):
                yield block
        finally:
            body.close()

    def delete(self, key: str) -> None:
        with self._errors():  # supprimer une clé absente n'est pas une erreur en S3
            self.client.delete_object(Bucket=self.bucket, Key=self._key(key))

    def _list_raw(self, prefix: str) -> list[str]:
        keys, token = [], None
        with self._errors():
            while True:
                extra = {"ContinuationToken": token} if token else {}
                page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=prefix, **extra)
                keys += [item["Key"] for item in page.get("Contents", [])]
                if not page.get("IsTruncated"):
                    return keys
                token = page["NextContinuationToken"]

    def delete_prefix(self, prefix: str) -> None:
        keys = self._list_raw(self._key(prefix.rstrip("/")) + "/")
        with self._errors():
            for start in range(0, len(keys), 1000):  # 1 000 clés au plus par requête
                self.client.delete_objects(Bucket=self.bucket, Delete={
                    "Objects": [{"Key": key} for key in keys[start:start + 1000]], "Quiet": True})

    def list(self, prefix: str) -> list[str]:
        raw = self._list_raw(self._key(prefix.rstrip("/")) + "/")
        return sorted(key[len(self.prefix):] for key in raw)

    def move(self, source: str, target: str) -> None:
        with self._errors():  # S3 n'a pas de « renommer » : copie, puis suppression
            self.client.copy_object(Bucket=self.bucket, Key=self._key(target),
                                    CopySource={"Bucket": self.bucket, "Key": self._key(source)})
            self.client.delete_object(Bucket=self.bucket, Key=self._key(source))

    @contextmanager
    def local_file(self, key: str) -> Iterator[Path]:
        """Copie temporaire, sous le même nom de fichier (la lecture du PDF s'en sert), effacée ensuite."""
        folder = Path(tempfile.mkdtemp(prefix="plico-"))
        try:
            path = folder / PurePosixPath(key).name
            with path.open("wb") as out:
                for block in self.iter_bytes(key):
                    out.write(block)
            yield path
        finally:
            shutil.rmtree(folder, ignore_errors=True)


Storage = LocalStorage | S3Storage


def s3_client(endpoint_url: str, access_key_id: str, secret_access_key: str, region: str = "auto"):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3", endpoint_url=endpoint_url, aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key, region_name=region or "auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"},
                      connect_timeout=10, read_timeout=60,
                      # Sommes de contrôle seulement quand l'API les exige : R2 n'accepte pas toutes
                      # celles que boto3 ajoute par défaut depuis 2025.
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"))


def make_storage(settings, local_root: Path | str = "data/pdfs") -> Storage:
    """Le stockage choisi dans .env : PLICO_STORAGE=s3 (R2…) ou local (par défaut)."""
    if settings.storage_backend == "s3":
        missing = [name for name, value in (("S3_ENDPOINT_URL", settings.s3_endpoint_url),
                                            ("S3_BUCKET", settings.s3_bucket),
                                            ("S3_ACCESS_KEY_ID", settings.s3_access_key_id),
                                            ("S3_SECRET_ACCESS_KEY", settings.s3_secret_access_key)) if not value]
        if missing:
            raise ValueError(f"PLICO_STORAGE=s3 : il manque {', '.join(missing)} dans la configuration.")
        client = s3_client(settings.s3_endpoint_url, settings.s3_access_key_id, settings.s3_secret_access_key,
                           settings.s3_region)
        return S3Storage(client, settings.s3_bucket)
    return LocalStorage(local_root)
