"""Actions avec validation humaine : l'agent propose, l'utilisateur décide, Plico applique."""
import json
import re

import pytest
from test_agent import CAUTION, DEADLINE, OfflineToolbox, ScriptedModel, _call
from test_pipeline import fresh_db, needs_db, sample_pdf, web_client  # noqa: F401 (fixture)

from plico import actions
from plico.agent import SourcePool, run_agent
from plico.providers.base import AssistantTurn
from plico.retrieve import SearchResult

ATTESTATION = SearchResult("rc.pdf", 4, "Article 7 : Dossier administratif",
                           "Le dossier administratif comprend une attestation fiscale et une attestation CNSS.", 0.7, 1)


# --- Préparation d'une proposition ----------------------------------------------------

def test_draft_items_checks_every_field_and_verifies_dates_in_sources():
    sources = [CAUTION, DEADLINE, ATTESTATION]
    items, errors = actions.draft_items([
        {"intitule": "Dépôt des plis", "type": "echeance", "date": "2026-12-15T10:00", "sources": [2]},
        {"intitule": "Dépôt des plis (erreur)", "type": "echeance", "date": "2026-12-16", "sources": [2]},
        {"intitule": "Attestation fiscale", "type": "piece", "sources": [3]},
        {"intitule": "Préparer la caution", "type": "tache"},
        {"intitule": "Visite", "type": "echeance"},  # échéance sans date
        {"intitule": "Réunion", "type": "echeance", "date": "15/12/2026"},  # format illisible
        {"intitule": "", "type": "piece"},
        {"intitule": "Inconnu", "type": "rendez-vous"},
        {"intitule": "Hors sources", "type": "piece", "sources": [9]},
    ], sources)
    assert [(i["label"], i["status"]) for i in items] == [
        ("Dépôt des plis", "ok"),  # 15/12/2026 10:00 retrouvé dans « 15 décembre 2026 à 10 heures »
        ("Dépôt des plis (erreur)", "warn"),  # 16/12 : absent du passage cité
        ("Attestation fiscale", "cited"),  # rien à vérifier, mais une source
        ("Préparer la caution", "uncited"),
        ("Hors sources", "uncited"),  # numéro de source inexistant : ignoré
    ]
    assert items[0]["sources"][0]["page"] == 3 and items[0]["due_at"].startswith("2026-12-15T10:00")
    assert items[1]["problems"] == ["16/12/2026"]
    assert len(errors) == 4 and "doit avoir une date" in errors[0] and "illisible" in errors[1]
    assert actions.draft_items([], sources) == ([], ["« taches » doit être une liste non vide."])


def test_agent_only_creates_a_proposal_and_says_it_awaits_validation(monkeypatch):
    created = []

    def fake_create(connection, project_id, title, items, kind="taches"):
        created.append(items)
        return {"id": 7, "kind": kind, "title": title, "items": items}

    monkeypatch.setattr(actions, "create_proposal", fake_create)
    proposal = _call("proposer_taches", "c2", titre="Checklist", taches=[
        {"intitule": "Dépôt des plis", "type": "echeance", "date": "2026-12-15T10:00", "sources": [1]},
        {"intitule": "Visite", "type": "echeance"}])
    model = ScriptedModel([
        AssistantTurn("", [_call("rechercher", "c1", requete="plis")], "scenario"),
        AssistantTurn("", [proposal], "scenario"),
        AssistantTurn("", [_call("proposer_taches", "c3", titre="Encore", taches=[
            {"intitule": "X", "type": "tache"}])], "scenario"),
        AssistantTurn("J'ai proposé d'ajouter la date de dépôt au suivi [1] : elle attend ta validation.", [], "scenario"),
    ])
    toolbox = OfflineToolbox()
    events = list(run_agent("Prépare l'échéancier", [], model, toolbox, "consignes"))

    result = model.received[2][1][-1].results[0]
    assert "EN ATTENTE de validation" in result.content and "Rien n'est encore ajouté" in result.content
    assert "Éléments écartés" in result.content and "doit avoir une date" in result.content
    assert len(created) == 1 and created[0][0]["status"] == "ok"
    second = model.received[3][1][-1].results[0]
    assert second.is_error and "déjà été faite" in second.content  # une seule proposition par question
    answer = events[-1]
    assert [p["id"] for p in answer["proposals"]] == [7]
    assert [s["summary"] for s in answer["steps"]][1] == "1 élément proposé, en attente de validation"


def test_follow_up_text_lists_tasks_and_pending_proposals():
    from datetime import datetime, timezone

    tasks = [{"kind": "echeance", "label": "Dépôt", "done": False,
              "due_at": datetime(2026, 12, 15, 9, tzinfo=timezone.utc)},
             {"kind": "piece", "label": "Attestation fiscale", "done": True, "due_at": None}]
    text = actions.follow_up_text(tasks, [{"title": "Checklist", "items": [1, 2]}])
    assert "(1/2 fait)" in text and "[fait] Pièce à fournir : Attestation fiscale" in text
    assert "Proposition en attente de validation : « Checklist » (2 éléments)" in text
    assert actions.follow_up_text([], []).startswith("Le suivi du projet est vide")


# --- Validation, avec la base --------------------------------------------------------

def _items():
    items, _ = actions.draft_items([
        {"intitule": "Dépôt des plis", "type": "echeance", "date": "2026-12-15T10:00", "sources": [1]},
        {"intitule": "Attestation fiscale", "type": "piece", "sources": [2]},
        {"intitule": "Attestation CNSS", "type": "piece", "sources": [2]},
    ], [DEADLINE, ATTESTATION])
    return items


@needs_db
def test_proposal_is_applied_once_with_only_the_chosen_items():
    from plico.db import create_project, get_project

    with fresh_db() as connection:
        project = create_project(connection, name="Suivi")
        first = actions.create_proposal(connection, project["id"], "Checklist", _items())
        assert get_project(connection, project["id"])["pending_proposals"] == 1
        assert actions.list_tasks(connection, project["id"]) == []  # rien avant validation

        decided = actions.decide_proposal(connection, first["id"], True, [0, 1])
        assert decided["added"] == 2 and decided["proposal"]["status"] == "validee"
        assert decided["proposal"]["accepted"] == [0, 1]
        tasks = actions.list_tasks(connection, project["id"])
        assert [(t["kind"], t["label"]) for t in tasks] == [("echeance", "Dépôt des plis"), ("piece", "Attestation fiscale")]
        assert tasks[0]["sources"][0]["page"] == 3 and tasks[0]["proposal_id"] == first["id"]
        with pytest.raises(actions.ProposalAlreadyDecided):  # un double clic n'ajoute rien de plus
            actions.decide_proposal(connection, first["id"], True)

        # Une nouvelle proposition qui reprend des éléments déjà suivis : pas de doublon.
        second = actions.create_proposal(connection, project["id"], "Encore", _items())
        again = actions.decide_proposal(connection, second["id"], True)
        assert again["added"] == 1 and again["duplicates"] == ["Dépôt des plis", "Attestation fiscale"]
        third = actions.create_proposal(connection, project["id"], "Refusée", _items())
        assert actions.decide_proposal(connection, third["id"], False)["proposal"]["status"] == "refusee"
        with pytest.raises(actions.AppError):
            actions.decide_proposal(connection, actions.create_proposal(
                connection, project["id"], "Vide", _items())["id"], True, [])

        done = actions.update_task(connection, tasks[1]["id"], done=True)
        assert done["done"] and done["done_at"] is not None
        assert actions.update_task(connection, tasks[1]["id"], done=False)["done_at"] is None
        summary = get_project(connection, project["id"])
        assert summary["open_tasks"] == 3 and summary["pending_proposals"] == 1
        assert summary["next_due"] == tasks[0]["due_at"]


@needs_db
def test_web_follow_up_from_agent_proposal_to_reminders(sample_pdf, tmp_path):
    from test_agent import _answer_citing

    def propose(messages):
        from plico.providers.base import ToolResults

        results = "\n".join(r.content for m in messages if isinstance(m, ToolResults) for r in m.results)
        number = next(n for n, page in re.findall(r'<source id="(\d+)" document="rc.pdf" page="(\d+)"', results)
                      if page == "3")
        return AssistantTurn("", [_call("proposer_taches", "p1", titre="Échéancier", taches=[
            {"intitule": "Dépôt des plis", "type": "echeance", "date": "2026-12-15T10:00", "sources": [int(number)]},
            {"intitule": "Préparer la caution provisoire", "type": "tache"}])], "scenario")

    model = ScriptedModel([
        AssistantTurn("", [_call("consulter_suivi", "s1"), _call("rechercher", "s2", requete="date limite plis")],
                      "scenario"),
        propose,
        _answer_citing("J'ai proposé d'ajouter le dépôt des plis [{n}] : à toi de valider.", ("rc.pdf", 3)),
    ])
    client, _ = web_client(tmp_path, model)
    pid = client.post("/api/projects", json={"name": "Suivi web"}).json()["id"]
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})

    with client.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Prépare l'échéancier"}) as response:
        answer = [json.loads(line) for line in response.iter_lines() if line][-1]
    assert answer["type"] == "answer" and answer["steps"][0]["summary"] == "0 élément dans le suivi"
    proposal_id = answer["proposals"][0]["id"]
    assert client.get(f"/api/projects/{pid}/tasks").json() == []  # l'agent n'a rien ajouté lui-même

    listed = client.get(f"/api/projects/{pid}/proposals").json()
    assert listed[0]["conversation_id"] == answer["conversation_id"] and listed[0]["status"] == "en_attente"
    assert [i["status"] for i in listed[0]["items"]] == ["ok", "uncited"]
    assert client.get(f"/api/projects/{pid}").json()["pending_proposals"] == 1

    accepted = client.post(f"/api/proposals/{proposal_id}/accept", json={"items": [0]}).json()
    assert accepted["added"] == 1
    assert client.post(f"/api/proposals/{proposal_id}/reject").status_code == 409
    assert client.post("/api/proposals/999/accept", json={}).status_code == 404

    added = client.post(f"/api/projects/{pid}/tasks", json={"kind": "piece", "label": "Attestation fiscale"}).json()
    assert client.post(f"/api/projects/{pid}/tasks", json={"kind": "echeance", "label": "Visite"}).status_code == 422
    assert client.patch(f"/api/tasks/{added['id']}", json={"done": True}).json()["done"] is True
    tasks = client.get(f"/api/projects/{pid}/tasks").json()
    assert [(t["label"], t["done"]) for t in tasks] == [("Dépôt des plis", False), ("Attestation fiscale", True)]
    assert client.patch(f"/api/tasks/{tasks[0]['id']}", json={"due_at": None}).status_code == 422

    reminders = client.get("/api/upcoming?days=365").json()
    assert [(r["label"], r["project_name"]) for r in reminders] == [("Dépôt des plis", "Suivi web")]
    assert client.delete(f"/api/tasks/{added['id']}").status_code == 200
    assert client.delete(f"/api/tasks/{added['id']}").status_code == 404
    assert client.get("/api/meta").json()["task_kinds"]["piece"] == "Pièce à fournir"


def test_pool_numbers_used_by_proposals_match_the_rendered_sources():
    pool = SourcePool()
    pool.render([DEADLINE])
    items, _ = actions.draft_items([{"intitule": "Dépôt", "type": "echeance", "date": "2026-12-15", "sources": [1]}],
                                   pool.sources)
    assert items[0]["sources"][0]["content"].startswith("Les plis") and items[0]["status"] == "ok"


# --- 4b : documents rédigés et go / no-go ------------------------------------------

LETTER = ("Objet : demande d'éclaircissements – appel d'offres n° 12/2026\n\n"
          "1. L'article 9 fixe le dépôt au 15 décembre 2026 à 10 heures [1] : confirmez-vous cette heure ?\n"
          "- Caution : 30 000 dirhams [2] ?\n"
          "Veuillez agréer, Madame, Monsieur, nos salutations distinguées.\n[à compléter : nom du signataire]")


def test_draft_document_is_checked_like_an_answer():
    item, errors = actions.draft_document("demande_eclaircissements", "  Demande   d'éclaircissements ", LETTER,
                                          [DEADLINE, CAUTION])
    assert errors == [] and item["title"] == "Demande d'éclaircissements"
    assert [s["number"] for s in item["sources"]] == [1, 2]
    statuses = {c["text"]: c["status"] for c in item["checks"]}
    assert statuses["15 décembre 2026"] == "ok" and statuses["30 000"] == "missing"  # 25 000 dans la source
    assert item["placeholders"] == 1 and "1" not in statuses  # « 1. » numérote une question
    assert actions.draft_document("lettre_inconnue", "x", "y", [])[0] is None
    assert actions.draft_document("courrier", "x", "   ", [])[1] == ["Le contenu du document est vide."]


def test_draft_assessment_validates_each_criterion():
    item, errors = actions.draft_assessment([
        {"critere": "Délai", "exigence": "Dépôt avant le 15 décembre 2026 à 10 heures", "evaluation": "vigilance",
         "commentaire": "14 jours", "sources": [1]},
        {"critere": "Références", "evaluation": "a_verifier", "commentaire": "Avons-nous 3 références ?"},
        {"critere": "Caution", "evaluation": "excellent"},
        {"evaluation": "favorable"},
    ], "a_approfondir", "Délai court.", [DEADLINE])
    assert [(c["criterion"], c["status"]) for c in item["criteria"]] == [("Délai", "ok"), ("Références", "uncited")]
    assert item["recommendation"] == "a_approfondir" and len(errors) == 2
    assert actions.draft_assessment([{"critere": "x", "evaluation": "favorable"}], "peut-etre", "", [])[0] is None


def test_word_export_removes_citations_and_highlights_what_is_missing():
    import io

    from docx import Document

    from plico.export import draft_to_docx, filename_for

    assert actions.clean_text("Dépôt le 15/12 [1]. Caution [2][3], lot 1 [4] : oui ?") == "Dépôt le 15/12. Caution, lot 1 : oui ?"
    document = Document(io.BytesIO(draft_to_docx("Demande d'éclaircissements", LETTER)))
    texts = [p.text for p in document.paragraphs]
    assert texts[0] == "Demande d'éclaircissements" and not any("[1]" in t for t in texts)
    assert any(p.style.name == "List Bullet" and p.text.startswith("Caution") for p in document.paragraphs)
    question = next(p for p in document.paragraphs if p.text.startswith("1. L'article 9"))
    assert not question.style.name.startswith("Heading")  # une question n'est pas un titre
    highlighted = [r.text for p in document.paragraphs for r in p.runs if r.font.highlight_color]
    assert highlighted == ["[à compléter : nom du signataire]"]
    assert filename_for("Demande d'éclaircissements – AO 12/2026") == "demande-declaircissements-ao-12-2026.docx"


def test_agent_drafts_a_document_without_saving_it(monkeypatch):
    def fake_create(connection, project_id, title, items, kind="taches"):
        return {"id": 9, "kind": kind, "title": title, "items": items}

    monkeypatch.setattr(actions, "create_proposal", fake_create)
    model = ScriptedModel([
        AssistantTurn("", [_call("rechercher", "c1", requete="plis")], "scenario"),
        AssistantTurn("", [_call("proposer_document", "c2", type="demande_eclaircissements",
                                 titre="Demande", contenu=LETTER)], "scenario"),
        AssistantTurn("J'ai proposé une demande d'éclaircissements : relis-la avant de l'enregistrer.", [], "scenario"),
    ])
    answer = list(run_agent("Rédige une demande d'éclaircissements", [], model, OfflineToolbox(), "consignes"))[-1]
    result = model.received[2][1][-1].results[0].content
    assert "EN ATTENTE de relecture" in result and "1 champ(s) [à compléter]" in result
    assert answer["proposals"][0]["kind"] == "document"
    assert answer["steps"][1]["summary"] == "brouillon proposé, en attente de relecture (1 champ(s) à compléter)"


def test_profile_is_given_to_the_agent():
    from plico.agent import system_instruction

    project = {"name": "P", "role": "soumissionnaire"}
    empty = system_instruction(project, [], profile={})
    assert empty.endswith("Mon entreprise : profil non renseigné.")
    filled = system_instruction(project, [], profile={"name": "Atlas Info", "signatory": "K. Bennani, gérant",
                                                      "description": "3 marchés de maintenance depuis 2023"})
    assert "Nom : Atlas Info" in filled and "Signataire : K. Bennani, gérant" in filled


@needs_db
def test_web_document_and_go_no_go_are_applied_only_as_the_user_decided(tmp_path):
    import os

    from plico.agent import ProjectToolbox
    from plico.db import connect

    client, _ = web_client(tmp_path)
    bidder = client.post("/api/projects", json={"name": "Soumission"}).json()["id"]
    buyer = client.post("/api/projects", json={"name": "Achat", "role": "acheteur"}).json()["id"]
    profile = client.put("/api/profile", json={"name": " Atlas Info ", "signatory": "", "description": "Maintenance"})
    assert profile.json()["name"] == "Atlas Info" and profile.json()["signatory"] is None

    with connect(os.environ["TEST_DATABASE_URL"]) as connection:
        letter, _ = actions.draft_document("demande_eclaircissements", "Demande", LETTER, [DEADLINE, CAUTION])
        doc = actions.create_proposal(connection, bidder, "Demande", [letter], "document")
        grid, _ = actions.draft_assessment([{"critere": "Délai", "evaluation": "vigilance"}], "go", "", [])
        go = actions.create_proposal(connection, bidder, "Go ?", [grid], "go_no_go")
        # Le go / no-go n'est pas proposé à l'agent d'un acheteur, et son outil reste fermé.
        buyer_tools = ProjectToolbox(connection, buyer, None)
        assert "proposer_go_no_go" not in [t.name for t in buyer_tools.tools]
        assert buyer_tools.run(_call("proposer_go_no_go", criteres=[], recommandation="go"),
                               SourcePool()).summary == "outil inconnu"
        assert ProjectToolbox(connection, bidder, None).profile["name"] == "Atlas Info"

    edited = LETTER.replace("[à compléter : nom du signataire]", "K. Bennani")
    saved = client.post(f"/api/proposals/{doc['id']}/accept", json={"title": "Demande AO 12", "content": edited}).json()
    assert saved["proposal"]["outcome"]["edited"] is True
    drafts = client.get(f"/api/projects/{bidder}/drafts").json()
    assert [(d["title"], d["content"]) for d in drafts] == [("Demande AO 12", edited)]
    word = client.get(f"/api/drafts/{drafts[0]['id']}/docx")
    assert word.status_code == 200 and word.content[:2] == b"PK"  # un .docx est une archive zip
    assert 'filename="demande-ao-12.docx"' in word.headers["content-disposition"]
    patched = client.patch(f"/api/drafts/{drafts[0]['id']}", json={"content": "Nouveau texte"}).json()
    assert patched["content"] == "Nouveau texte"

    assert client.post(f"/api/proposals/{go['id']}/accept", json={}).status_code == 422  # pas de décision
    decided = client.post(f"/api/proposals/{go['id']}/accept", json={"decision": "no_go", "note": "Trop court"}).json()
    assert decided["proposal"]["outcome"] == {"decision": "no_go", "note": "Trop court", "followed_recommendation": False}
    assert client.get(f"/api/projects/{bidder}").json()["status"] == "abandonne"  # le no-go s'applique
    assert client.get(f"/api/projects/{bidder}/decision").json()["outcome"]["decision"] == "no_go"
    assert client.delete(f"/api/drafts/{drafts[0]['id']}").status_code == 200
    assert client.get(f"/api/drafts/{drafts[0]['id']}/docx").status_code == 404


def test_buyer_documents_are_offered_to_the_agent():
    from plico.agent import TOOLS

    schema = next(t for t in TOOLS if t.name == "proposer_document").parameters["properties"]["type"]["enum"]
    for doc_type in ("avis_rectificatif", "demande_complements", "lettre_notification", "lettre_rejet", "courrier"):
        assert doc_type in schema
    item, _ = actions.draft_document("avis_rectificatif", "Avis rectificatif n° 1",
                                     "Article 9 : la date du 15 décembre 2026 [1] est remplacée par "
                                     "[à compléter : nouvelle date].", [DEADLINE])
    assert item["placeholders"] == 1 and actions.document_problems(item) == []
