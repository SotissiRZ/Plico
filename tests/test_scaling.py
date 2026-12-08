"""Montée en charge : appels simultanés au modèle d'IA, plusieurs processus du serveur."""
import threading
import time

import pytest
from test_accounts import _app
from test_pipeline import fresh_db, needs_db

from plico import accounts
from plico.providers import chain
from plico.providers.chain import GenerationUnavailable, ModelChain


class SlowModel:
    """Un modèle qui met un peu de temps à répondre, et compte les appels en cours."""

    name, provider, context_tokens = "lent", "test", 100_000

    def __init__(self):
        self.running = self.peak = 0
        self.lock = threading.Lock()

    def generate(self, system, prompt, schema=None):
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.05)
        with self.lock:
            self.running -= 1
        return "ok"


def test_calls_beyond_the_limit_wait_their_turn_instead_of_failing():
    model = SlowModel()
    models = ModelChain([model], max_concurrent=2)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(models.generate("s", "p"))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == ["ok"] * 8  # toutes servies
    assert model.peak == 2  # jamais plus de 2 à la fois chez le fournisseur


def test_a_call_that_waits_too_long_gets_a_clear_message(monkeypatch):
    monkeypatch.setattr(chain, "SLOT_WAIT_SECONDS", 0.01)
    models = ModelChain([SlowModel()], max_concurrent=1)
    models.slots.acquire()  # la seule place est prise
    with pytest.raises(GenerationUnavailable, match="très sollicité"):
        models.generate("s", "p")
    models.slots.release()
    assert models.generate("s", "p") == "ok"


def test_each_server_process_builds_its_own_app(monkeypatch):
    from plico import web

    seen = {}
    monkeypatch.setattr(web, "create_app", lambda **kwargs: seen.update(kwargs) or "app")
    monkeypatch.setenv("PLICO_TRUST_PROXY", "1")
    assert web.create_app_from_env() == "app" and seen == {"trust_proxy": True}


# --- Trouvés par le test de charge (python -m plico load-test) --------------------------------

@needs_db
def test_many_simultaneous_requests_never_deadlock_on_a_small_pool(tmp_path):
    """Réserve de 2 connexions, 60 requêtes à la fois : toutes servies. Sans la limite de la
    dépendance `db`, les requêtes en attente d'une connexion prenaient tous les fils du serveur,
    celles qui en avaient une ne pouvaient plus s'exécuter, et tout échouait au bout de 10 s."""
    import asyncio
    import socket

    import httpx
    import uvicorn

    with fresh_db() as connection:
        accounts.create_user(connection, "charge@plico.local", "mot-de-passe-solide")
    app, _client_class = _app(tmp_path, db_pool_size=2)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        while not server.started:
            time.sleep(0.05)

        async def burst() -> list[int]:
            async with httpx.AsyncClient(base_url=base, headers={"Origin": base}, timeout=30) as client:
                assert (await client.post("/api/auth/login", json={
                    "email": "charge@plico.local", "password": "mot-de-passe-solide"})).status_code == 200
                responses = await asyncio.gather(*(client.get("/api/projects") for _ in range(60)))
            return [response.status_code for response in responses]

        assert asyncio.run(burst()) == [200] * 60  # sans la limite : des 503 au bout de 10 s
    finally:
        server.should_exit = True


def test_the_agent_holds_a_connection_only_while_a_tool_runs():
    """Pendant que le modèle réfléchit (plusieurs secondes), l'agent ne garde aucune connexion."""
    from contextlib import contextmanager

    from plico.agent import ProjectToolbox, SourcePool, ToolCall

    held = []

    @contextmanager
    def borrow():
        held.append(True)
        try:
            yield "connexion"
        finally:
            held.pop()

    class Toolbox(ProjectToolbox):
        def __init__(self):
            self.borrow, self.project_id, self.proposals = borrow, 1, []

        def _calculate(self, pool, expression):
            assert self.connection == "connexion" and held  # empruntée pendant l'outil
            return super()._calculate(pool, expression)

    toolbox = Toolbox()
    toolbox.run(ToolCall("1", "calculer", {"expression": "2 + 2"}), SourcePool())
    assert held == [] and toolbox.connection is None  # rendue aussitôt après


def test_the_fake_ai_used_by_the_load_test_answers_like_a_provider():
    import httpx

    from plico.loadtest import EMBEDDING_DIM, FakeAI, percentile

    fake = FakeAI(delay=0.01)
    try:
        chat = httpx.post(fake.url + "/chat/completions", json={"messages": []}).json()
        assert chat["choices"][0]["message"]["content"]
        vectors = httpx.post(fake.url + "/embeddings", json={"input": ["a", "b"]}).json()["data"]
        assert len(vectors) == 2 and len(vectors[0]["embedding"]) == EMBEDDING_DIM
        assert fake.calls == 1 and fake.peak == 1
    finally:
        fake.stop()
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.95) == 10 and percentile([], 0.5) == 0


@needs_db
def test_the_load_test_refuses_a_database_with_real_accounts():
    import os

    from plico.loadtest import prepare_database

    with fresh_db() as connection:
        accounts.create_user(connection, "vraie.personne@cabinet.ma", "mot-de-passe-solide")
    with pytest.raises(SystemExit, match=r"compte\(s\) réel"):
        prepare_database(os.environ["TEST_DATABASE_URL"], 3)
