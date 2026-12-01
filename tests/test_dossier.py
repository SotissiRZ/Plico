"""Dossier de réponse : pièces permanentes, validité au dépôt, suggestions, « prêt à déposer », export."""
import io
import json
import os
import zipfile
from datetime import date, datetime, timedelta

import pytest
from test_pipeline import DIM, HashEmbedder, fresh_db, needs_db

from plico import accounts, dossier

PASSWORD = "mot-de-passe-solide"


def test_validity_is_read_in_the_requirement():
    assert dossier.validity_from_text("Attestation fiscale datant de moins d'un an") == 12
    assert dossier.validity_from_text("attestation CNSS de moins de trois (03) mois") == 3
    assert dossier.validity_from_text("Casier judiciaire de moins de 6 mois") == 6
    assert dossier.validity_from_text("Registre du commerce") is None
    assert dossier._months_before(date(2027, 3, 31), 1) == date(2027, 2, 28)
    assert dossier._months_before(date(2027, 1, 15), 3) == date(2026, 10, 15)


def test_validity_is_checked_at_the_deposit_date():
    deposit = date(2027, 1, 15)
    assert dossier.check_validity({"issued_on": date(2026, 12, 1)}, 3, deposit) == ("fourni", "")
    status, why = dossier.check_validity({"issued_on": date(2026, 9, 1)}, 3, deposit)
    assert status == "expire" and "postérieure au 15/10/2026" in why
    status, why = dossier.check_validity({"issued_on": date(2026, 12, 1), "expires_on": date(2027, 1, 10)}, None, deposit)
    assert status == "expire" and "Expire le 10/01/2027" in why
    assert dossier.check_validity({"issued_on": None}, 3, deposit)[0] == "a_verifier"
    assert dossier.check_validity({"issued_on": date(2026, 12, 1)}, 3, None)[0] == "a_verifier"


class Matcher:
    """Faux modèle : rapproche l'attestation fiscale, rien pour le reste."""

    def __init__(self):
        self.prompts = []

    def generate(self, system, prompt, schema=None):
        self.prompts.append(prompt)
        import re

        tasks = dict(re.findall(r"task_id=(\d+) : ([^\n(]+)", prompt))
        pieces = dict((label.strip(), int(id_)) for id_, label in re.findall(r"piece_id=(\d+) : [^—]+— ([^\n]+)", prompt))
        matches = []
        for task_id, label in tasks.items():
            fiscal = "fiscale" in label
            matches.append({"task_id": int(task_id), "piece_id": pieces.get("Attestation fiscale 2026") if fiscal else 999,
                            "commentaire": "" if fiscal else "à demander à la CNSS"})
        return json.dumps({"rapprochements": matches})


def _client(tmp_path, generator=None):
    from fastapi.testclient import TestClient

    from plico.config import Settings
    from plico.web import create_app

    app = create_app(Settings(os.environ["TEST_DATABASE_URL"], embedding_model="gemini-embedding-001",
                              embedding_dim=DIM), HashEmbedder(), generator, tmp_path / "pdfs", inline_jobs=True)
    return app, TestClient


def _login(app, client_class, email):
    client = client_class(app)
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    return client


def _upload(client, kind, label, issued_on="", expires_on="", name="piece.pdf"):
    return client.post("/api/company-documents", files={"file": (name, b"%PDF-1.4 contenu", "application/pdf")},
                       data={"kind": kind, "label": label, "issued_on": issued_on, "expires_on": expires_on})


@needs_db
def test_bid_dossier_from_pieces_to_deposit(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "soum@plico.local", PASSWORD)
        accounts.create_user(connection, "autre@plico.local", PASSWORD)
    matcher = Matcher()
    app, client_class = _client(tmp_path, matcher)
    me, other = _login(app, client_class, "soum@plico.local"), _login(app, client_class, "autre@plico.local")

    # « Mes pièces » : rangées à part, et inaccessibles aux autres comptes.
    today = datetime.now().astimezone().date()
    fiscal = _upload(me, "attestation_fiscale", "Attestation fiscale 2026", (today - timedelta(days=30)).isoformat()).json()
    old = _upload(me, "attestation_sociale", "CNSS ancienne", (today - timedelta(days=200)).isoformat()).json()
    registre = _upload(me, "registre_commerce", "Registre du commerce").json()
    assert _upload(me, "autre", "Script", name="x.exe").status_code == 422
    assert _upload(me, "inconnu", "X").status_code == 422
    assert me.get(f"/api/company-documents/{fiscal['id']}/file").content == b"%PDF-1.4 contenu"
    assert other.get(f"/api/company-documents/{fiscal['id']}/file").status_code == 404
    assert other.get("/api/company-documents").json()["documents"] == []

    deadline = (datetime.now().astimezone() + timedelta(days=20)).replace(microsecond=0)
    pid = me.post("/api/projects", json={"name": "AO dossier", "deadline": deadline.isoformat()}).json()["id"]
    task = lambda label: me.post(f"/api/projects/{pid}/tasks", json={"kind": "piece", "label": label}).json()["id"]  # noqa: E731
    t_fiscal, t_cnss = task("Attestation fiscale datant de moins d'un an"), task("Attestation CNSS de moins de 3 mois")
    t_registre, t_offre = task("Registre du commerce"), task("Offre financière signée")
    state = me.get(f"/api/projects/{pid}/dossier").json()
    assert [p["status"] for p in state["pieces"]] == ["manquant"] * 4 and not state["ready"]

    # Suggestions de l'IA : seulement des identifiants réels, et « à confirmer ».
    job = me.post(f"/api/projects/{pid}/dossier/suggest").json()
    assert job["status"] == "done" and job["result"]["suggested"] == 4
    assert "piece_id=" in matcher.prompts[0] and "Offre financière signée" in matcher.prompts[0]
    state = {p["task_id"]: p for p in me.get(f"/api/projects/{pid}/dossier").json()["pieces"]}
    assert state[t_fiscal]["status"] == "a_confirmer" and state[t_fiscal]["provider"]["id"] == fiscal["id"]
    assert state[t_cnss]["status"] == "manquant" and state[t_cnss]["why"] == "à demander à la CNSS"  # id 999 écarté
    assert state[t_cnss]["validity_months"] == 3

    # Choix de l'utilisateur : confirmé, et la validité est calculée au dépôt.
    assign = lambda t, body: me.put(f"/api/tasks/{t}/piece", json=body)  # noqa: E731
    assign(t_fiscal, {"company_document_id": fiscal["id"]})
    assign(t_cnss, {"company_document_id": old["id"]})
    assign(t_registre, {"company_document_id": registre["id"]})
    assert other.put(f"/api/tasks/{t_fiscal}/piece", json={"company_document_id": fiscal["id"]}).status_code == 404
    other_piece = _upload(other, "autre", "Pas à moi").json()
    assert assign(t_offre, {"company_document_id": other_piece["id"]}).status_code == 404  # la pièce d'un autre
    attached = me.post(f"/api/tasks/{t_offre}/attachment", files={"file": ("offre signée.pdf", b"%PDF offre")}).json()
    assert attached["attachment_name"] == "offre signée.pdf"
    state = {p["task_id"]: p for p in me.get(f"/api/projects/{pid}/dossier").json()["pieces"]}
    assert [state[t]["status"] for t in (t_fiscal, t_cnss, t_registre, t_offre)] == ["fourni", "expire", "fourni", "fourni"]
    assert "moins de 3 mois" in state[t_cnss]["why"]

    # Nouvelle attestation : tout est prêt, sauf la tâche « obtenir le DAO ».
    fresh = _upload(me, "attestation_sociale", "CNSS récente", today.isoformat()).json()
    assign(t_cnss, {"company_document_id": fresh["id"]})
    me.post(f"/api/projects/{pid}/tasks", json={"kind": "tache", "label": "Faire signer l'offre"})
    state = me.get(f"/api/projects/{pid}/dossier").json()
    assert state["blockers"] == ["Tâche à faire : Faire signer l'offre"] and not state["ready"]
    todo = next(t for t in me.get(f"/api/projects/{pid}/tasks").json() if t["kind"] == "tache")
    me.patch(f"/api/tasks/{todo['id']}", json={"done": True})
    assert me.get(f"/api/projects/{pid}/dossier").json()["ready"] is True

    archive = zipfile.ZipFile(io.BytesIO(me.get(f"/api/projects/{pid}/dossier.zip").content))
    assert archive.namelist() == ["00 - Bordereau des pièces.docx", "01 - Attestation fiscale datant de moins dun an.pdf",
                                  "02 - Attestation CNSS de moins de 3 mois.pdf", "03 - Registre du commerce.pdf",
                                  "04 - Offre financière signée.pdf"]
    assert archive.read("04 - Offre financière signée.pdf") == b"%PDF offre"
    assert other.get(f"/api/projects/{pid}/dossier.zip").status_code == 404

    deposited = me.post(f"/api/projects/{pid}/deposit").json()
    assert deposited["status"] == "soumis" and deposited["submitted_at"]
    buyer = me.post("/api/projects", json={"name": "Achat", "role": "acheteur"}).json()["id"]
    assert me.post(f"/api/projects/{buyer}/deposit").status_code == 422

    # Supprimer une pièce la retire du dossier ; supprimer le compte efface ses fichiers.
    assert me.delete(f"/api/company-documents/{registre['id']}").status_code == 200
    state = {p["task_id"]: p for p in me.get(f"/api/projects/{pid}/dossier").json()["pieces"]}
    assert state[t_registre]["status"] == "manquant"
    folder = tmp_path / "pdfs" / "_entreprises"
    assert any(folder.rglob("*.pdf"))
    my_folder = dossier.company_dir(tmp_path / "pdfs", me.get("/api/me").json()["id"])
    me.request("DELETE", "/api/me", json={"password": PASSWORD})
    assert not my_folder.exists() and len(list(folder.rglob("*.pdf"))) == 1  # seul le fichier de l'autre compte reste


@pytest.mark.parametrize("text, months", [("de moins de douze mois", 12), ("datant de moins de 2 ans", 24)])
def test_validity_units(text, months):
    assert dossier.validity_from_text(text) == months
