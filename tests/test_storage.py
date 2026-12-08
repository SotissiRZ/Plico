"""Stockage des fichiers (disque ou R2), e-mails par Brevo, sauvegarde de la base."""
import io
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from test_pipeline import DIM, HashEmbedder, needs_db, sample_pdf  # noqa: F401 (fixture)

from plico import backup, dossier, mail
from plico.config import Settings
from plico.errors import AppError, ServiceUnavailable
from plico.storage import LocalStorage, S3Storage, make_storage


class FakeS3:
    """Un bucket R2 simulé : les appels boto3 utilisés par S3Storage, avec la pagination des listes."""

    PAGE = 2  # petites pages : la suite (ContinuationToken) est testée

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.down = False

    def _check(self, bucket):
        if self.down:
            raise EndpointConnectionError(endpoint_url="https://r2.exemple")
        assert bucket == "plico"

    def put_object(self, Bucket, Key, Body):
        self._check(Bucket)
        self.objects[Key] = bytes(Body)

    def get_object(self, Bucket, Key):
        self._check(Bucket)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def head_object(self, Bucket, Key):
        self._check(Bucket)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self._check(Bucket)
        self.objects.pop(Key, None)

    def delete_objects(self, Bucket, Delete):
        self._check(Bucket)
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)

    def copy_object(self, Bucket, Key, CopySource):
        self._check(Bucket)
        self.objects[Key] = self.objects[CopySource["Key"]]

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        self._check(Bucket)
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + self.PAGE]
        more = start + self.PAGE < len(keys)
        return {"Contents": [{"Key": k} for k in page], "IsTruncated": more,
                **({"NextContinuationToken": str(start + self.PAGE)} if more else {})}


@pytest.fixture(params=["local", "s3"])
def storage(request, tmp_path):
    return LocalStorage(tmp_path / "fichiers") if request.param == "local" else S3Storage(FakeS3(), "plico")


def test_both_storages_behave_the_same(storage):
    storage.write("12/rc.pdf", b"%PDF-1")
    storage.write("12/.incoming/abc/cps.pdf", b"%PDF-2")
    storage.write("12/.pieces/3-4-caution.pdf", b"%PDF-3")
    storage.write("120/autre.pdf", b"%PDF-4")  # « 120 » ne doit pas être pris pour « 12 »
    assert storage.read("12/rc.pdf") == b"%PDF-1" and storage.exists("12/rc.pdf")
    assert storage.size("12/rc.pdf") == 6 and storage.size("12/absent.pdf") is None
    assert b"".join(storage.iter_bytes("12/rc.pdf")) == b"%PDF-1"
    assert storage.list("12") == ["12/.incoming/abc/cps.pdf", "12/.pieces/3-4-caution.pdf", "12/rc.pdf"]
    assert storage.list("99") == []

    storage.move("12/.incoming/abc/cps.pdf", "12/cps.pdf")
    assert storage.read("12/cps.pdf") == b"%PDF-2" and not storage.exists("12/.incoming/abc/cps.pdf")
    with storage.local_file("12/cps.pdf") as path:  # la lecture des PDF se fait sur un fichier local
        assert path.name == "cps.pdf" and path.read_bytes() == b"%PDF-2"

    storage.delete("12/rc.pdf")
    storage.delete("12/rc.pdf")  # supprimer un fichier absent n'est pas une erreur
    assert not storage.exists("12/rc.pdf")
    storage.delete_prefix("12")
    assert storage.list("12") == [] and storage.read("120/autre.pdf") == b"%PDF-4"
    with pytest.raises(FileNotFoundError):
        storage.read("12/cps.pdf")


@pytest.mark.parametrize("key", ["../secret", "/etc/passwd", "12/../../x", "a\\b", "", "12/./x"])
def test_a_key_never_leaves_the_storage(storage, key):
    with pytest.raises(ValueError):
        storage.write(key, b"x")


def test_storage_outage_is_a_clear_temporary_error():
    client = FakeS3()
    storage = S3Storage(client, "plico")
    client.down = True
    with pytest.raises(ServiceUnavailable, match="stockage des fichiers"):
        storage.write("1/rc.pdf", b"%PDF")


def test_s3_prefix_keeps_backups_apart():
    client = FakeS3()
    S3Storage(client, "plico", prefix="_sauvegardes").write("db/x.dump", b"1")
    assert list(client.objects) == ["_sauvegardes/db/x.dump"]
    assert S3Storage(client, "plico", prefix="_sauvegardes").list("db") == ["db/x.dump"]


def test_storage_is_chosen_by_the_configuration(tmp_path):
    assert make_storage(Settings("postgresql://x/x"), tmp_path).kind == "local"
    with pytest.raises(ValueError, match="S3_BUCKET"):
        make_storage(Settings("postgresql://x/x", storage_backend="s3", s3_endpoint_url="https://r2.exemple",
                              s3_access_key_id="id", s3_secret_access_key="secret"))
    remote = make_storage(Settings("postgresql://x/x", storage_backend="s3", s3_bucket="plico",
                                   s3_endpoint_url="https://compte.r2.cloudflarestorage.com",
                                   s3_access_key_id="id", s3_secret_access_key="secret"))
    assert remote.kind == "s3" and remote.bucket == "plico"


def test_uploaded_pieces_are_checked_in_memory():
    assert dossier.read_limited(io.BytesIO(b"%PDF-1.7"), 100, "trop gros") == b"%PDF-1.7"
    with pytest.raises(AppError, match="trop gros"):
        dossier.read_limited(io.BytesIO(b"x" * 101), 100, "trop gros")
    with pytest.raises(AppError, match="vide"):
        dossier.read_limited(io.BytesIO(b""), 100, "trop gros")
    with pytest.raises(AppError, match="PDF"):
        dossier.check_signature(b"<html>", ".pdf")


# --- E-mails par Brevo --------------------------------------------------------------------------

def test_mail_goes_through_brevo_when_configured():
    seen = []

    def brevo(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"messageId": "<1@brevo>"})

    settings = Settings("postgresql://x/x", brevo_api_key="cle-brevo", smtp_from="Plico <rappels@plico.app>")
    assert mail.send_mail(settings, "alice@exemple.com", "Objet", "Texte", httpx.MockTransport(brevo)) is True
    request = seen[0]
    assert str(request.url) == mail.BREVO_URL and request.headers["api-key"] == "cle-brevo"
    assert json.loads(request.content) == {"sender": {"email": "rappels@plico.app", "name": "Plico"},
                                           "to": [{"email": "alice@exemple.com"}], "subject": "Objet",
                                           "textContent": "Texte"}


def test_brevo_refusal_and_outage_are_retryable_mail_errors():
    settings = Settings("postgresql://x/x", brevo_api_key="cle", smtp_from="rappels@plico.app")
    refused = httpx.MockTransport(lambda r: httpx.Response(400, json={"message": "sender not valid"}))
    with pytest.raises(OSError, match="sender not valid"):  # OSError : les appelants réessaient plus tard
        mail.send_mail(settings, "a@b.c", "x", "y", refused)

    def down(request):
        raise httpx.ConnectError("injoignable")

    with pytest.raises(mail.MailError, match="injoignable"):
        mail.send_mail(settings, "a@b.c", "x", "y", httpx.MockTransport(down))


def test_without_mail_service_the_message_is_only_logged():
    assert mail.send_mail(Settings("postgresql://x/x"), "a@b.c", "x", "y") is False


# --- Sauvegarde de la base ----------------------------------------------------------------------

def test_backup_is_stored_and_old_ones_are_pruned():
    storage = S3Storage(FakeS3(), "plico", prefix="_sauvegardes")
    now = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
    storage.write(f"db/plico-db-{now - timedelta(days=20):%Y-%m-%d_%H%M}.dump", b"vieux")
    storage.write(f"db/plico-db-{now - timedelta(days=3):%Y-%m-%d_%H%M}.dump", b"recent")
    storage.write("db/notes.txt", b"pas une sauvegarde")
    report = backup.run_backup(Settings("postgresql://x/x", backup_keep_days=14), storage, now,
                               dump=lambda url: b"PGDMP-contenu")
    assert report == {"key": "db/plico-db-2026-12-07_0300.dump", "size": 13, "removed": 1}
    assert storage.list("db") == ["db/notes.txt", "db/plico-db-2026-12-04_0300.dump",
                                  "db/plico-db-2026-12-07_0300.dump"]


def test_backup_storage_follows_the_configuration():
    s3 = dict(storage_backend="s3", s3_bucket="plico", s3_endpoint_url="https://r2.exemple",
              s3_access_key_id="id", s3_secret_access_key="secret")
    assert backup.backup_storage(Settings("postgresql://x/x", **s3)).prefix == "_sauvegardes/"
    apart = backup.backup_storage(Settings("postgresql://x/x", s3_backup_bucket="plico-sauvegardes", **s3))
    assert apart.bucket == "plico-sauvegardes" and apart.prefix == ""
    assert backup.backup_storage(Settings("postgresql://x/x")).kind == "local"


# --- Parcours complet avec R2 (simulé) ----------------------------------------------------------

@needs_db
def test_upload_read_and_delete_with_r2(sample_pdf, tmp_path):
    from fastapi.testclient import TestClient
    from test_pipeline import TEST_EMAIL, TEST_PASSWORD, create_user, fresh_db

    from plico.web import create_app

    with fresh_db() as connection:
        create_user(connection, TEST_EMAIL, TEST_PASSWORD)
    bucket = FakeS3()
    settings = Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001", embedding_dim=DIM)
    app = create_app(settings, HashEmbedder(), None, tmp_path / "jamais-utilise", inline_jobs=True,
                     storage=S3Storage(bucket, "plico"))
    client = TestClient(app)
    client.post("/api/auth/login", json={"email": TEST_EMAIL, "password": TEST_PASSWORD})
    pid = client.post("/api/projects", json={"name": "Marché R2"}).json()["id"]
    uploaded = client.post(f"/api/projects/{pid}/documents",
                           files={"file": ("rc.pdf", sample_pdf.read_bytes(), "application/pdf")})
    assert uploaded.json()["status"] == "done", uploaded.text
    assert list(bucket.objects) == [f"{pid}/rc.pdf"]  # rangé dans le projet, plus rien en attente
    document_id = uploaded.json()["result"]["document_id"]
    served = client.get(f"/api/documents/{document_id}/file")
    assert served.status_code == 200 and served.content == sample_pdf.read_bytes()
    assert served.headers["content-type"] == "application/pdf"

    piece = client.post("/api/company-documents", data={"kind": "registre_commerce", "label": "Registre"},
                        files={"file": ("Registre été.pdf", b"%PDF-1.7 registre", "application/pdf")}).json()
    file = client.get(f"/api/company-documents/{piece['id']}/file")
    assert file.content == b"%PDF-1.7 registre"
    assert file.headers["content-disposition"] == "attachment; filename*=utf-8''Registre%20%C3%A9t%C3%A9.pdf"
    assert not (tmp_path / "jamais-utilise").exists()  # rien sur le disque du serveur

    assert client.delete(f"/api/projects/{pid}").status_code == 200
    assert [k for k in bucket.objects if not k.startswith("_entreprises/")] == []
