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
    """Faux modèle : l'attestation fiscale pour l'exigence fiscale, toutes les références pour les
    attestations de bonne exécution, et un identifiant inventé (999) pour la CNSS."""

    def __init__(self):
        self.prompts = []

    def generate(self, system, prompt, schema=None):
        self.prompts.append(prompt)
        import re

        tasks = dict(re.findall(r"task_id=(\d+) \(\d+ document\(s\) demandé\(s\)\) : ([^\n]+)", prompt))
        pieces = re.findall(r"piece_id=(\d+) : ([^—]+)— ([^\n]+)", prompt)
        matches = []
        for task_id, label in tasks.items():
            if "fiscale" in label:
                ids = [int(i) for i, _kind, name in pieces if "fiscale" in name]
            elif "bonne exécution" in label:
                ids = [int(i) for i, kind, _name in pieces if "bonne exécution" in kind]
            else:
                ids = [999]
            matches.append({"task_id": int(task_id), "piece_ids": ids,
                            "commentaire": "" if ids != [999] else "à demander à la CNSS"})
        return json.dumps({"rapprochements": matches})


def test_required_count_is_read_in_the_requirement():
    assert dossier.required_from_text("Trois (03) attestations de bonne exécution") == 3
    assert dossier.required_from_text("les 3 derniers bilans certifiés") == 3
    assert dossier.required_from_text("Deux CV du personnel clé") == 2
    assert dossier.required_from_text("Attestation fiscale datant de moins de trois mois") == 1
    assert dossier.required_from_text("trois (3) dernières années de chiffre d'affaires") == 1
    assert dossier.required_from_text("Caution de 500 000 FCFA") == 1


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
def test_bid_dossier_with_several_documents_per_piece(tmp_path):
    with fresh_db() as connection:
        accounts.create_user(connection, "soum@plico.local", PASSWORD)
        accounts.create_user(connection, "autre@plico.local", PASSWORD)
    matcher = Matcher()
    app, client_class = _client(tmp_path, matcher)
    me, other = _login(app, client_class, "soum@plico.local"), _login(app, client_class, "autre@plico.local")

    # « Mes pièces » : rangées à part, et inaccessibles aux autres comptes.
    today = datetime.now().astimezone().date()
    days_ago = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    fiscal = _upload(me, "attestation_fiscale", "Attestation fiscale 2026", days_ago(30)).json()
    refs = [_upload(me, "references", f"Référence {n}", days_ago(10)).json() for n in ("Santé", "Éducation")]
    old_ref = _upload(me, "references", "Référence Douanes", days_ago(4000), expires_on=days_ago(5)).json()
    old_cnss = _upload(me, "attestation_sociale", "CNSS ancienne", days_ago(200)).json()
    assert _upload(me, "autre", "Script", name="x.exe").status_code == 422
    assert _upload(me, "inconnu", "X").status_code == 422
    assert me.get(f"/api/company-documents/{fiscal['id']}/file").content == b"%PDF-1.4 contenu"
    assert other.get(f"/api/company-documents/{fiscal['id']}/file").status_code == 404
    assert other.get("/api/company-documents").json()["documents"] == []

    deadline = (datetime.now().astimezone() + timedelta(days=20)).replace(microsecond=0)
    pid = me.post("/api/projects", json={"name": "AO dossier", "deadline": deadline.isoformat()}).json()["id"]
    task = lambda label: me.post(f"/api/projects/{pid}/tasks", json={"kind": "piece", "label": label}).json()["id"]  # noqa: E731
    t_fiscal, t_refs = task("Attestation fiscale datant de moins d'un an"), task("Trois (03) attestations de bonne exécution")
    t_cnss, t_offre = task("Attestation CNSS de moins de 3 mois"), task("Offre financière signée")
    pieces = lambda: {p["task_id"]: p for p in me.get(f"/api/projects/{pid}/dossier").json()["pieces"]}  # noqa: E731
    state = pieces()
    assert state[t_refs]["required"] == 3 and state[t_fiscal]["required"] == 1
    assert {p["status"] for p in state.values()} == {"manquant"}

    # Suggestions de l'IA : plusieurs documents par pièce, identifiants réels seulement, à confirmer.
    assert me.post(f"/api/projects/{pid}/dossier/suggest").json()["result"]["suggested"] == 4
    assert "(3 document(s) demandé(s))" in matcher.prompts[0]
    state = pieces()
    assert {p["label"] for p in state[t_refs]["providers"]} == {"Référence Douanes", "Référence Santé", "Référence Éducation"}
    assert state[t_refs]["status"] == "expire" and "Expire le" in state[t_refs]["why"]  # le pire l'emporte
    assert state[t_fiscal]["status"] == "a_confirmer"
    assert state[t_cnss]["providers"] == [] and state[t_cnss]["note"] == "à demander à la CNSS"  # 999 écarté

    # L'utilisateur : retire la référence périmée, confirme les autres. 2 valables sur 3 : incomplet.
    douanes = next(p for p in state[t_refs]["providers"] if p["label"] == "Référence Douanes")
    assert other.delete(f"/api/providers/{douanes['id']}").status_code == 404
    me.delete(f"/api/providers/{douanes['id']}")
    for provider in pieces()[t_refs]["providers"] + pieces()[t_fiscal]["providers"]:
        assert me.post(f"/api/providers/{provider['id']}/confirm").status_code == 200
    state = pieces()
    assert state[t_refs]["status"] == "incomplet" and state[t_refs]["provided"] == 2
    assert "2 sur 3" in state[t_refs]["why"] and state[t_fiscal]["status"] == "fourni"

    # Une nouvelle suggestion ne touche plus aux pièces choisies par l'utilisateur.
    assert me.post(f"/api/projects/{pid}/dossier/suggest").json()["result"]["suggested"] == 2

    # Le dossier n'exige finalement que deux références : correction à la main.
    assert me.put(f"/api/tasks/{t_refs}/requirement", json={"required_count": 2}).status_code == 200
    assert pieces()[t_refs]["status"] == "fourni"
    add = lambda t, body: me.post(f"/api/tasks/{t}/providers", json=body)  # noqa: E731
    assert add(t_cnss, {"company_document_id": old_cnss["id"]}).status_code == 201
    assert add(t_cnss, {}).status_code == 422
    other_piece = _upload(other, "autre", "Pas à moi").json()
    assert add(t_offre, {"company_document_id": other_piece["id"]}).status_code == 404  # la pièce d'un autre
    assert other.post(f"/api/tasks/{t_offre}/providers", json={"company_document_id": other_piece["id"]}).status_code == 404
    state = pieces()
    assert state[t_cnss]["status"] == "expire" and "moins de 3 mois" in state[t_cnss]["why"]
    for name in ("offre signée.pdf", "annexe prix.pdf"):
        me.post(f"/api/tasks/{t_offre}/attachment", files={"file": (name, f"%PDF {name}".encode())})
    assert [p["label"] for p in pieces()[t_offre]["providers"]] == ["offre signée.pdf", "annexe prix.pdf"]

    # CNSS récente à la place de l'ancienne : prêt, une fois la tâche faite.
    me.delete(f"/api/providers/{pieces()[t_cnss]['providers'][0]['id']}")
    add(t_cnss, {"company_document_id": _upload(me, "attestation_sociale", "CNSS récente", today.isoformat()).json()["id"]})
    me.post(f"/api/projects/{pid}/tasks", json={"kind": "tache", "label": "Faire signer l'offre"})
    state = me.get(f"/api/projects/{pid}/dossier").json()
    assert state["blockers"] == ["Tâche à faire : Faire signer l'offre"] and not state["ready"]
    todo = next(t for t in me.get(f"/api/projects/{pid}/tasks").json() if t["kind"] == "tache")
    me.patch(f"/api/tasks/{todo['id']}", json={"done": True})
    assert me.get(f"/api/projects/{pid}/dossier").json()["ready"] is True

    archive = zipfile.ZipFile(io.BytesIO(me.get(f"/api/projects/{pid}/dossier.zip").content))
    assert archive.namelist() == [
        "00 - Bordereau des pièces.docx", "01 - Attestation fiscale datant de moins dun an.pdf",
        "02a - Trois 03 attestations de bonne exécution.pdf", "02b - Trois 03 attestations de bonne exécution.pdf",
        "03 - Attestation CNSS de moins de 3 mois.pdf",
        "04a - Offre financière signée.pdf", "04b - Offre financière signée.pdf"]
    assert archive.read("04b - Offre financière signée.pdf") == b"%PDF annexe prix.pdf"
    assert other.get(f"/api/projects/{pid}/dossier.zip").status_code == 404

    deposited = me.post(f"/api/projects/{pid}/deposit").json()
    assert deposited["status"] == "soumis" and deposited["submitted_at"]
    buyer = me.post("/api/projects", json={"name": "Achat", "role": "acheteur"}).json()["id"]
    assert me.post(f"/api/projects/{buyer}/deposit").status_code == 422

    # Supprimer une pièce la retire des dossiers ; supprimer le compte efface ses fichiers.
    assert me.delete(f"/api/company-documents/{refs[0]['id']}").status_code == 200
    assert pieces()[t_refs]["status"] == "incomplet"
    folder = tmp_path / "pdfs" / "_entreprises"
    my_folder = tmp_path / "pdfs" / dossier.company_prefix(me.get("/api/me").json()["id"])
    me.request("DELETE", "/api/me", json={"password": PASSWORD})
    assert not my_folder.exists() and len(list(folder.rglob("*.pdf"))) == 1  # seul le fichier de l'autre compte reste
    assert old_ref  # (utilisée plus haut par la suggestion)


@pytest.mark.parametrize("text, months", [("de moins de douze mois", 12), ("datant de moins de 2 ans", 24)])
def test_validity_units(text, months):
    assert dossier.validity_from_text(text) == months


@needs_db
def test_migration_15_keeps_the_choices_made_before():
    from plico import db

    connection = db.connect(os.environ["TEST_DATABASE_URL"])
    fresh_db().close()
    connection.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public; CREATE EXTENSION vector;")
    connection.commit()
    for sql in (db._migration_1(DIM), db.MIGRATION_2_PROJECTS, db.MIGRATION_3_CONVERSATIONS, db.MIGRATION_4_FICHES,
                db.MIGRATION_5_MARKET_TYPE, db.MIGRATION_6_INDEX_AND_READING, db.MIGRATION_7_ACTIONS,
                db.MIGRATION_8_DOCUMENTS_AND_DECISIONS, db.MIGRATION_9_ACCOUNTS, db.MIGRATION_10_JOBS_KEYS_REMINDERS,
                db.MIGRATION_11_PASSWORD_RESET, db._migration_12(DIM), db.MIGRATION_13_WATCH_DIGEST_AND_PROJECTS,
                db.MIGRATION_14_BID_DOSSIER):
        connection.execute(sql)
    user = connection.execute("INSERT INTO users (email, password_hash) VALUES ('m@x.y', 'h') RETURNING id").fetchone()[0]
    project = connection.execute("INSERT INTO projects (name, owner_id) VALUES ('P', %s) RETURNING id", (user,)).fetchone()[0]
    piece = connection.execute("INSERT INTO company_documents (user_id, kind, label, filename, stored_name, size) "
                               "VALUES (%s, 'references', 'Réf', 'r.pdf', 'x.pdf', 1) RETURNING id", (user,)).fetchone()[0]
    connection.execute("INSERT INTO tasks (project_id, kind, label, company_document_id, attachment_name, matched_by) "
                       "VALUES (%s, 'piece', 'A', %s, 'ancien.pdf', 'ia'), (%s, 'piece', 'B', NULL, 'offre.pdf', NULL), "
                       "(%s, 'piece', 'C', NULL, NULL, NULL)", (project, piece, project, project))
    connection.execute(db.MIGRATION_15_SEVERAL_DOCUMENTS_PER_PIECE)
    rows = connection.execute("SELECT t.label, p.company_document_id IS NOT NULL, p.attachment_name, p.matched_by "
                              "FROM task_providers p JOIN tasks t ON t.id = p.task_id ORDER BY t.label").fetchall()
    connection.rollback()
    connection.close()
    assert rows == [("A", True, None, "ia"), ("B", False, "offre.pdf", "utilisateur")]  # une pièce par tâche, sans doublon
