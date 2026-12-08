"""Agent : boucle d'outils, outils du projet, traduction par chaque fournisseur, route web.

Aucun service d'IA n'est appelé : le modèle est simulé (ScriptedModel) ou ses requêtes partent
vers un faux serveur local, comme dans test_pipeline.py.
"""
import json
from contextlib import nullcontext

import httpx
import pytest
from test_pipeline import (  # noqa: F401 (sample_pdf est une fixture)
    HashEmbedder, _anthropic_with_fake_server, fresh_db, needs_db, sample_pdf, web_client,
)

from plico.agent import (
    CLOSING_NOTICE, LAST_TURN_NOTICE, OUT_OF_TURNS, TOOLS, Outcome, ProjectToolbox, SourcePool, calculate, french_number,
    history_messages, run_agent, system_instruction,
)
from plico.providers.base import (
    AssistantTurn, TemporaryError, ToolCall, ToolResult, ToolResults, UserText,
)
from plico.retrieve import SearchResult

CAUTION = SearchResult("rc.pdf", 2, "Article 5 : Caution provisoire",
                       "La caution provisoire est fixée à 25 000 dirhams par lot.", 0.9, 1)
DEADLINE = SearchResult("rc.pdf", 3, "Article 9 : Date limite",
                        "Les plis doivent être déposés avant le 15 décembre 2026 à 10 heures.", 0.8, 1)


class ScriptedModel:
    """Faux modèle : joue un scénario tour par tour et garde ce qu'il a reçu."""

    name, provider, context_tokens = "scenario", "test", 100_000

    def __init__(self, turns):
        self.turns = list(turns)
        self.received = []

    def chat(self, system, messages, tools):
        self.received.append((system, list(messages), [t.name for t in tools]))
        turn = self.turns.pop(0)
        return turn(messages) if callable(turn) else turn


class OfflineToolbox(ProjectToolbox):
    """Les vrais outils de l'agent, sans base de données : la recherche renvoie des passages fixes."""

    def __init__(self, results=(CAUTION, DEADLINE)):
        self.connection, self.project_id, self.proposals = None, 1, []
        self.borrow = lambda: nullcontext(None)  # chaque outil « emprunte » une connexion : ici, aucune
        self.documents = [{"id": 1, "filename": "rc.pdf", "pages": 3}]
        self.document_id = None
        self.results = list(results)
        self.queries = []

    def _search(self, pool, requete, document=None):
        self.queries.append(requete)
        words = requete.lower().split()
        results = [r for r in self.results if any(word in r.content.lower() for word in words)]
        if not results:
            return Outcome("Aucun passage trouvé pour cette recherche.", "aucun passage")
        return Outcome(pool.render(results), f"{len(results)} passages")


def _call(name, call_id="c1", **arguments):
    return ToolCall(call_id, name, arguments)


# --- Outils déterministes -------------------------------------------------------------

def test_calculate_is_safe_and_reads_french_numbers():
    assert calculate("25 000 * 3") == 75_000
    assert calculate("1,5*2") == 3
    assert calculate("(120000+85000)*1.2") == pytest.approx(246_000)
    for forbidden in ["__import__('os').system('dir')", "open('x')", "2**1000", "1/0", "a+1", "1+"]:
        with pytest.raises(ValueError):
            calculate(forbidden)
    assert french_number(75_000) == "75 000"
    assert french_number(1234.5) == "1 234,50"


def test_day_counter_is_a_citable_and_verifiable_source():
    from datetime import date

    from plico.agent import count_days

    assert count_days(date(2026, 12, 1), date(2026, 12, 15)) == (14, 10)  # 2 week-ends
    assert count_days(date(2026, 1, 28), date(2026, 3, 2)) == (33, 23)  # change de mois
    pool = SourcePool()
    outcome = OfflineToolbox().run(_call("compter_jours", debut="2026-12-01", fin="2026-12-15"), pool)
    assert outcome.summary == "14 jours (10 ouvrés)"
    assert pool.sources[0].content.startswith("Du 01/12/2026 au 15/12/2026 : 14 jours calendaires")
    answer = "Il reste 14 jours depuis le 1er décembre 2026 [1]."
    from plico.verify import verify_answer

    assert {c.status for c in verify_answer(answer, pool.sources)} == {"ok"}
    assert OfflineToolbox().run(_call("compter_jours", debut="15/12", fin="x"), pool).is_error


def test_source_pool_keeps_one_number_per_passage():
    pool = SourcePool()
    first = pool.render([CAUTION, DEADLINE])
    again = pool.render([DEADLINE])
    assert '<source id="1" document="rc.pdf" page="2"' in first
    assert '<source id="2"' in again and len(pool.sources) == 2  # relu : même numéro


def test_history_is_given_without_old_citation_numbers():
    messages = history_messages([("Montant de la caution ?", "La caution est de 25 000 dirhams [1][3].")])
    assert messages == [UserText("Montant de la caution ?"), AssistantTurn("La caution est de 25 000 dirhams .")]


def test_system_instruction_gives_project_context_and_today():
    from datetime import datetime

    project = {"name": "Climatisation", "role": "soumissionnaire", "market_type": "public",
               "reference": "AO 12/2026", "organization": None, "deadline": None}
    text = system_instruction(project, [{"filename": "rc.pdf", "pages": 3}], datetime(2026, 12, 1, 9, 30))
    assert "Projet : Climatisation" in text and "Référence : AO 12/2026" in text
    assert "01/12/2026 09:30" in text and "rc.pdf (3 pages)" in text


# --- La boucle -------------------------------------------------------------------------

def test_agent_runs_several_tools_then_answers_with_verified_citations():
    model = ScriptedModel([
        AssistantTurn("Je cherche la caution, puis je calcule le total.", [
            _call("rechercher", "c1", requete="caution"),
            _call("calculer", "c2", expression="25 000 * 3"),
        ], "scenario"),
        AssistantTurn("La caution provisoire est de 25 000 dirhams par lot [1], "
                      "soit 75 000 dirhams pour les trois lots [2].", [], "scenario"),
    ])
    events = list(run_agent("Caution totale pour 3 lots ?", [], model, OfflineToolbox(), "consignes"))

    assert [e["type"] for e in events] == ["note", "step", "step", "step", "step", "answer"]
    assert [(e["label"], e["status"]) for e in events if e["type"] == "step"] == [
        ("Recherche : « caution »", "running"), ("Recherche : « caution »", "done"),
        ("Calcul : 25 000 * 3", "running"), ("Calcul : 25 000 * 3", "done")]
    answer = events[-1]
    assert answer["mode"] == "agent" and answer["cited"] == [1, 2]
    assert answer["sources"][1]["filename"] == "Calcul de Plico"  # le calcul est une source citable
    assert [(c["text"], c["status"]) for c in answer["checks"]] == [("25 000", "ok"), ("75 000", "ok")]
    assert [s["summary"] for s in answer["steps"]] == ["1 passages", "= 75 000"]

    # 2e tour : la question, le tour du modèle tel quel, puis TOUS les résultats d'un coup.
    _system, messages, tools = model.received[1]
    assert tools == [t.name for t in TOOLS]
    assert isinstance(messages[0], UserText) and messages[1].tool_calls[1].name == "calculer"
    results = messages[2].results
    assert [r.call_id for r in results] == ["c1", "c2"] and not any(r.is_error for r in results)
    assert '<source id="1" document="rc.pdf" page="2"' in results[0].content


def test_agent_reports_tool_errors_to_the_model_and_stops_after_max_turns():
    always_searching = AssistantTurn("", [_call("rechercher", "x", requete="tout")], "scenario")
    model = ScriptedModel([
        AssistantTurn("", [ToolCall("a", "supprimer_tout", {}), ToolCall("b", "lire_page", {}, invalid="{oups"),
                           _call("lire_page", "c", document="absent.pdf", page=1)], "scenario"),
        always_searching, always_searching, always_searching,
    ])
    events = list(run_agent("Question", [], model, OfflineToolbox(), "consignes", max_turns=3))

    errors = model.received[1][1][-1].results
    assert [r.is_error for r in errors] == [True, True, True]
    assert "Outil inconnu" in errors[0].content and "illisibles" in errors[1].content
    assert "Documents du projet : rc.pdf" in errors[2].content
    # Avant le dernier tour, le modèle est prié de conclure ; puis un tour de clôture sans
    # nouvel outil. S'il cherche encore, on s'arrête.
    assert model.received[2][1][-1] == UserText(LAST_TURN_NOTICE)
    assert model.received[3][1][-1] == UserText(CLOSING_NOTICE)
    assert events[-1]["answer"] == OUT_OF_TURNS


def test_closing_turn_reports_what_was_done_on_the_last_turn():
    searching = AssistantTurn("", [_call("rechercher", "x", requete="caution")], "scenario")
    model = ScriptedModel([searching, searching,
                           AssistantTurn("La caution est de 25 000 dirhams par lot [1].", [], "scenario")])
    answer = list(run_agent("Caution ?", [], model, OfflineToolbox(), "consignes", max_turns=2))[-1]
    assert answer["answer"].startswith("La caution") and answer["cited"] == [1]


def test_agent_with_a_direct_answer_has_no_steps():
    model = ScriptedModel([AssistantTurn("Bonjour ! Pose-moi une question sur le dossier.", [], "scenario")])
    answer = list(run_agent("Bonjour", [("Q ?", "R [1].")], model, OfflineToolbox(), "consignes"))[-1]
    assert answer["steps"] == [] and answer["sources"] == []
    assert model.received[0][1][:2] == [UserText("Q ?"), AssistantTurn("R .")]


def test_chain_falls_back_to_the_backup_model_during_a_loop(monkeypatch):
    from plico import retry
    from plico.providers.chain import ModelChain

    class Model:
        provider, context_tokens = "test", 1000

        def __init__(self, name, outcome):
            self.name, self.outcome = name, outcome

        def chat(self, system, messages, tools):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
    chain = ModelChain([Model("principal", TemporaryError("surchargé", "test")),
                        Model("secours", AssistantTurn("Réponse", [], "secours"))])
    assert chain.chat("s", [UserText("q")], TOOLS).model == "secours"


# --- Traduction par fournisseur ------------------------------------------------------

def test_openai_compatible_adapter_translates_tool_calls():
    from plico.providers.openai_compat import OpenAICompatClient, OpenAICompatModel

    bodies = []
    replies = [
        {"choices": [{"message": {"role": "assistant", "content": None, "reasoning_content": "réflexion",
                                  "tool_calls": [
                                      {"id": "call_1", "type": "function",
                                       "function": {"name": "rechercher", "arguments": '{"requete": "caution"}'}},
                                      {"id": "call_2", "type": "function",
                                       "function": {"name": "calculer", "arguments": "{cassé"}}]}}]},
        {"choices": [{"message": {"role": "assistant", "content": "La caution est de 25 000 dirhams [1]."}}]},
    ]

    def server(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=replies.pop(0))

    client = OpenAICompatClient("xai", "https://api.example/v1", "cle", transport=httpx.MockTransport(server))
    model = OpenAICompatModel(client, "grok-test")
    turn = model.chat("consignes", [UserText("Caution ?")], TOOLS)
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("call_1", "rechercher", {"requete": "caution"}), ("call_2", "calculer", {})]
    assert turn.tool_calls[1].invalid == "{cassé"  # JSON cassé : signalé au modèle, pas de plantage
    assert bodies[0]["tools"][0] == {"type": "function", "function": {
        "name": "rechercher", "description": TOOLS[0].description, "parameters": TOOLS[0].parameters}}
    assert bodies[0]["messages"][0] == {"role": "system", "content": "consignes"}

    final = model.chat("consignes", [UserText("Caution ?"), turn, ToolResults([
        ToolResult("call_1", "rechercher", "<source id=\"1\">…</source>"),
        ToolResult("call_2", "calculer", "Arguments illisibles", True)])], TOOLS)
    assert final.text == "La caution est de 25 000 dirhams [1]." and not final.tool_calls
    replayed = bodies[1]["messages"][2]
    assert replayed["reasoning_content"] == "réflexion" and replayed["tool_calls"][0]["id"] == "call_1"
    assert bodies[1]["messages"][3:] == [
        {"role": "tool", "tool_call_id": "call_1", "content": "<source id=\"1\">…</source>"},
        {"role": "tool", "tool_call_id": "call_2", "content": "Erreur : Arguments illisibles"}]

    # Un autre modèle reçoit la version commune (arguments réécrits en JSON).
    other = OpenAICompatModel(client, "autre")._messages(turn)[0]
    assert "reasoning_content" not in other
    assert json.loads(other["tool_calls"][0]["function"]["arguments"]) == {"requete": "caution"}


def test_anthropic_adapter_translates_tool_use_and_replays_thinking():
    from plico.providers.claude import AnthropicModel

    tool_turn = {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "thinking", "thinking": "", "signature": "sig-raisonnement"},
                    {"type": "text", "text": "Je cherche."},
                    {"type": "tool_use", "id": "toolu_1", "name": "rechercher", "input": {"requete": "caution"}}],
        "stop_reason": "tool_use", "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}
    final = {**tool_turn, "id": "msg_2", "stop_reason": "end_turn",
             "content": [{"type": "text", "text": "La caution est de 25 000 dirhams [1]."}]}
    client, requests = _anthropic_with_fake_server([(200, tool_turn, {}), (200, final, {})])
    model = AnthropicModel("claude-opus-5-5", client=client)

    turn = model.chat("consignes", [UserText("Caution ?")], TOOLS)
    assert turn.text == "Je cherche." and turn.tool_calls == [ToolCall("toolu_1", "rechercher", {"requete": "caution"})]
    body = requests[0][2]
    assert body["tools"][0] == {"name": "rechercher", "description": TOOLS[0].description,
                                "input_schema": TOOLS[0].parameters}
    assert body["fallbacks"] == "default" and "tool_choice" not in body

    answer = model.chat("consignes", [UserText("Caution ?"), turn, ToolResults([
        ToolResult("toolu_1", "rechercher", "passages")])], TOOLS)
    assert answer.text.startswith("La caution")
    assistant, results = requests[1][2]["messages"][1:]
    assert assistant["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-raisonnement"}
    assert results == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "passages", "is_error": False}]}

    # Vers un autre modèle (secours) : texte et appels seulement, sans le raisonnement signé.
    rebuilt = AnthropicModel("claude-haiku-5-5", client=client)._message(turn)
    assert [block["type"] for block in rebuilt["content"]] == ["text", "tool_use"]


def test_gemini_adapter_translates_function_calls_and_keeps_signatures():
    from types import SimpleNamespace

    from google.genai import types

    from plico.providers.gemini import FOREIGN_SIGNATURE, GeminiModel

    calls = []
    replies = [
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
            types.Part(text="réflexion", thought=True),
            types.Part(text="Je cherche."),
            types.Part(function_call=types.FunctionCall(id="f1", name="rechercher", args={"requete": "caution"}),
                       thought_signature=b"signature-gemini")]))]),
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
            types.Part(text="La caution est de 25 000 dirhams [1].")]))]),
    ]

    def generate_content(model, contents, config):
        calls.append((contents, config))
        return replies.pop(0)

    model = GeminiModel("cle-test", "gemini-test")
    model.client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    turn = model.chat("consignes", [UserText("Caution ?")], TOOLS)
    assert turn.text == "Je cherche."  # la pensée (thought) n'est pas du texte de réponse
    assert turn.tool_calls == [ToolCall("f1", "rechercher", {"requete": "caution"})]
    config = calls[0][1]
    assert config.automatic_function_calling.disable is True
    assert config.tools[0].function_declarations[0].parameters_json_schema == TOOLS[0].parameters

    model.chat("consignes", [UserText("Caution ?"), turn, ToolResults([
        ToolResult("f1", "rechercher", "passages"), ToolResult("f2", "calculer", "impossible", True)])], TOOLS)
    contents = calls[1][0]
    assert contents[1].parts[2].thought_signature == b"signature-gemini"  # renvoyée à l'identique
    responses = [p.function_response for p in contents[2].parts]
    assert [(r.id, r.name, r.response) for r in responses] == [
        ("f1", "rechercher", {"result": "passages"}), ("f2", "calculer", {"error": "impossible"})]

    rebuilt = GeminiModel("cle-test", "gemini-autre")._content(turn)
    assert rebuilt.parts[-1].thought_signature == FOREIGN_SIGNATURE


# --- De bout en bout, avec la base ----------------------------------------------------

def _answer_citing(text: str, filename_page: tuple[str, int]):
    """Tour final qui cite le passage voulu, retrouvé dans les résultats d'outils reçus."""
    def turn(messages):
        results = "\n".join(r.content for m in messages if isinstance(m, ToolResults) for r in m.results)
        import re

        for number, document, page in re.findall(r'<source id="(\d+)" document="([^"]+)" page="(\d+)"', results):
            if (document, int(page)) == filename_page:
                return AssistantTurn(text.format(n=number), [], "scenario")
        raise AssertionError(f"passage {filename_page} non retrouvé")
    return turn


@needs_db
def test_project_toolbox_reads_pages_and_stays_in_its_project(sample_pdf):
    from plico.db import create_project
    from plico.ingest import ingest_pdf

    with fresh_db() as connection:
        embedder = HashEmbedder()
        mine = create_project(connection, name="Mien")
        other = create_project(connection, name="Autre")
        ingest_pdf(connection, sample_pdf, embedder, mine["id"])
        ingest_pdf(connection, sample_pdf, embedder, other["id"])

        toolbox = ProjectToolbox(connection, mine["id"], embedder)
        pool = SourcePool()
        found = toolbox.run(_call("rechercher", requete="caution provisoire"), pool)
        assert "25 000 dirhams" in found.content and found.summary.endswith("rc.pdf p. 1, 2, 3")
        page = toolbox.run(_call("lire_page", document="RC", page=3), pool)
        assert "15 décembre 2026" in page.content and not page.is_error
        assert toolbox.run(_call("lire_page", document="rc.pdf", page=9), pool).is_error
        assert toolbox.run(_call("consulter_fiche"), pool).summary == "pas de fiche"
        # Tous les passages viennent du projet ouvert, jamais de l'autre.
        mine_ids = {d["id"] for d in toolbox.documents}
        assert {s.document_id for s in pool.sources} <= mine_ids


@needs_db
def test_web_agent_streams_steps_and_saves_the_exchange(sample_pdf, tmp_path):
    model = ScriptedModel([
        AssistantTurn("", [_call("rechercher", requete="caution provisoire")], "scenario"),
        _answer_citing("La caution provisoire est fixée à 25 000 dirhams [{n}].", ("rc.pdf", 2)),
        AssistantTurn("", [_call("rechercher", requete="date limite dépôt des plis")], "scenario"),
        _answer_citing("Avant le 15 décembre 2026 à 10 heures [{n}].", ("rc.pdf", 3)),
    ])
    client, _ = web_client(tmp_path, model)
    pid = client.post("/api/projects", json={"name": "Agent"}).json()["id"]
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})

    with client.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Montant de la caution ?"}) as response:
        assert response.headers["content-type"].startswith("application/x-ndjson")
        events = [json.loads(line) for line in response.iter_lines() if line]
    assert [e["type"] for e in events] == ["step", "step", "answer"]
    assert events[1]["status"] == "done" and "rc.pdf p." in events[1]["summary"]
    answer = events[-1]
    assert [(c["text"], c["status"]) for c in answer["checks"]] == [("25 000", "ok")]
    assert "Projet : Agent" in model.received[0][0]  # contexte du projet dans les consignes

    # Question de suite : l'agent reçoit l'historique de la conversation, sans reformulation.
    cid = answer["conversation_id"]
    with client.stream("POST", f"/api/projects/{pid}/agent",
                       json={"query": "Et la date limite ?", "conversation_id": cid}) as response:
        follow_up = [json.loads(line) for line in response.iter_lines() if line][-1]
    assert follow_up["conversation_id"] == cid
    assert model.received[2][1][:2] == [UserText("Montant de la caution ?"),
                                        AssistantTurn("La caution provisoire est fixée à 25 000 dirhams .")]
    messages = client.get(f"/api/conversations/{cid}").json()["messages"]
    assert [m["payload"]["mode"] for m in messages if m["role"] == "assistant"] == ["agent", "agent"]
    assert messages[1]["payload"]["steps"][0]["tool"] == "rechercher"


@needs_db
def test_web_agent_error_becomes_a_readable_event_and_nothing_is_saved(sample_pdf, tmp_path, monkeypatch):
    from plico import retry
    from plico.providers.chain import ModelChain

    class Down:
        name, provider, context_tokens = "panne", "test", 1000

        def chat(self, system, messages, tools):
            raise TemporaryError("surchargé", "test")

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
    client, _ = web_client(tmp_path, ModelChain([Down()]))
    pid = client.post("/api/projects", json={"name": "Panne"}).json()["id"]
    with sample_pdf.open("rb") as f:
        client.post(f"/api/projects/{pid}/documents", files={"file": ("rc.pdf", f, "application/pdf")})
    with client.stream("POST", f"/api/projects/{pid}/agent", json={"query": "Caution ?"}) as response:
        events = [json.loads(line) for line in response.iter_lines() if line]
    assert events == [{"type": "error", "detail": events[0]["detail"]}]
    assert "ne répond pas" in events[0]["detail"]
    assert client.get(f"/api/projects/{pid}/conversations").json() == []
    assert client.post("/api/projects/999/agent", json={"query": "x"}).status_code == 404


def test_a_crashing_tool_is_reported_to_the_model_not_to_the_user():
    class Broken(OfflineToolbox):
        def _fiche(self, pool):
            raise KeyError("number")  # un bug dans un outil

    model = ScriptedModel([
        AssistantTurn("", [_call("consulter_fiche", "f1")], "scenario"),
        AssistantTurn("Je n'ai pas pu lire la fiche ; voici ce que je sais.", [], "scenario"),
    ])
    events = list(run_agent("Résume", [], model, Broken(), "consignes"))
    result = model.received[1][1][-1].results[0]
    assert result.is_error and "erreur interne" in result.content
    assert events[-1]["type"] == "answer" and events[-1]["steps"][0]["status"] == "error"


@needs_db
def test_fiche_tool_reads_fiches_saved_in_the_old_format(sample_pdf):
    from plico.db import create_project, save_fiche
    from plico.ingest import ingest_pdf

    with fresh_db() as connection:
        project = create_project(connection, name="Ancienne fiche")
        ingest_pdf(connection, sample_pdf, HashEmbedder(), project["id"])
        old_source = {"filename": "rc.pdf", "page": 2, "section": None, "score": 1.0,
                      "content": "La caution provisoire est fixée à 25 000 dirhams.", "document_id": None}
        save_fiche(connection, project["id"], {  # sources sans « number » : numéro = position
            "fields": {"caution_provisoire": {"valeur": "25 000 dirhams", "sources": [1], "status": "ok"}},
            "sources": [old_source], "method": "recherche", "passages_read": 1})
        outcome = ProjectToolbox(connection, project["id"], HashEmbedder()).run(_call("consulter_fiche"), SourcePool())
        assert "Caution provisoire : 25 000 dirhams [1]" in outcome.content and not outcome.is_error
