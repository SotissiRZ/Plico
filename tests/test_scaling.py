"""Montée en charge : appels simultanés au modèle d'IA, plusieurs processus du serveur."""
import threading
import time

import pytest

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
