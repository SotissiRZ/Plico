"""Test de charge : des dizaines d'utilisateurs simulés sur un vrai serveur Plico, sans coût d'IA.

    python -m plico load-test --database-url postgresql://…/ao_charge --users 60 --duration 60

Ce que fait la commande, de bout en bout :
1. lance un faux fournisseur d'IA (compatible OpenAI) sur cette machine : il répond après un délai
   réglable, comme un vrai modèle, et compte les appels simultanés qu'il reçoit ;
2. lance le vrai serveur (`plico serve`, avec ses processus, sa réserve de connexions, ses freins),
   branché sur ce faux fournisseur et sur une base DÉDIÉE au test ;
3. crée des comptes de test (…@charge.plico.test), puis fait agir chaque utilisateur simulé comme
   une personne pressée : tableau de bord, ouverture d'un projet, question à l'agent, avec une
   courte pause entre deux actions ;
4. mesure chaque requête (médiane, 95e centile, maximum, échecs), puis efface les comptes de test.

Chaque utilisateur simulé a sa propre adresse IP (en-tête X-Forwarded-For, que le serveur lit
comme derrière un proxy) : sinon les freins par adresse les arrêteraient tous ensemble, ce qui
n'arrive pas en vrai. Pour la même raison, et parce qu'il paierait l'IA, ce test ne vise jamais
le site en ligne.
"""
import asyncio
import json
import os
import random
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from plico import accounts
from plico.db import connect, init_schema

DOMAIN = "charge.plico.test"
PASSWORD = "mot-de-passe-de-charge"
EMBEDDING_DIM = 768
QUESTIONS = ("Quelle est la date limite de dépôt ?", "Quelles pièces administratives faut-il fournir ?",
             "Le marché est-il alloti ?", "Quel est le montant de la caution provisoire ?")


# --- Faux fournisseur d'IA ------------------------------------------------------------------

class FakeAI:
    """Serveur compatible OpenAI : chat (réponse après un délai) et embeddings (vecteurs fixes)."""

    def __init__(self, delay: float):
        self.delay, self.calls, self.running, self.peak = delay, 0, 0, 0
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):  # silencieux
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
                if self.path.endswith("/embeddings"):
                    inputs = body.get("input")
                    count = len(inputs) if isinstance(inputs, list) else 1
                    answer = {"data": [{"index": i, "embedding": [0.01] * EMBEDDING_DIM} for i in range(count)]}
                else:
                    with fake.lock:
                        fake.calls += 1
                        fake.running += 1
                        fake.peak = max(fake.peak, fake.running)
                    try:  # un vrai modèle met plusieurs secondes, plus ou moins
                        time.sleep(fake.delay * random.uniform(0.6, 1.4))
                    finally:
                        with fake.lock:
                            fake.running -= 1
                    answer = {"choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": "Réponse du faux modèle utilisé pour le test de charge."}}],
                        "usage": {"prompt_tokens": 1000, "completion_tokens": 50}}
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()


# --- Mesures ---------------------------------------------------------------------------------

@dataclass
class Results:
    durations: dict = field(default_factory=lambda: defaultdict(list))
    failures: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(int)))

    def record(self, action: str, seconds: float, problem: str | None) -> None:
        self.durations[action].append(seconds)
        if problem:
            self.failures[action][problem] += 1


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))] if ordered else 0.0


def _problem(response: httpx.Response) -> str | None:
    if response.status_code < 400:
        return None
    try:
        detail = response.json().get("detail", "")
    except ValueError:
        detail = ""
    return f"{response.status_code} {detail}"[:90]


# --- Utilisateurs simulés ---------------------------------------------------------------------

# Un seul contexte TLS pour tous : sans lui, chaque client httpx relit les certificats racines
# (une demi-seconde de calcul), ce qui bloque tous les autres utilisateurs simulés et fausse les
# mesures (le premier essai attribuait au serveur 5 s de « connexion » qui venaient de là).
_TLS = ssl.create_default_context()

class VirtualUser:
    def __init__(self, number: int, base_url: str, results: Results):
        self.email = f"utilisateur-{number}@{DOMAIN}"
        # Une adresse IP différente par utilisateur, comme en vrai (10.x.y.z : réseau privé, jamais routé).
        ip = f"10.{number // 62500 % 256}.{number // 250 % 250}.{number % 250 + 1}"
        self.client = httpx.AsyncClient(base_url=base_url, timeout=120, verify=_TLS,
                                        headers={"X-Forwarded-For": ip, "Origin": base_url})
        self.results, self.project_id = results, None

    async def timed(self, action: str, method: str, path: str, **kwargs) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            response = await self.client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            self.results.record(action, time.perf_counter() - started, f"réseau : {type(error).__name__}")
            return None
        self.results.record(action, time.perf_counter() - started, _problem(response))
        return response

    async def start(self) -> bool:
        login = await self.timed("connexion", "POST", "/api/auth/login",
                                 json={"email": self.email, "password": PASSWORD})
        if login is None or login.status_code != 200:
            return False
        created = await self.timed("création de projet", "POST", "/api/projects",
                                   json={"name": "Projet de charge", "role": "soumissionnaire"})
        if created is None or created.status_code >= 400:
            return False
        self.project_id = created.json()["id"]
        return True

    async def dashboard(self) -> None:
        await asyncio.gather(self.timed("tableau de bord", "GET", "/api/me"),
                             self.timed("tableau de bord", "GET", "/api/projects"))

    async def open_project(self) -> None:
        project = f"/api/projects/{self.project_id}"
        await asyncio.gather(*(self.timed("ouverture de projet", "GET", project + suffix)
                               for suffix in ("", "/documents", "/tasks", "/proposals", "/conversations")))

    async def ask_agent(self) -> None:
        """Comme l'écran : on lit le flux jusqu'à la réponse (ou l'erreur) de l'agent."""
        started, problem = time.perf_counter(), None
        try:
            async with self.client.stream("POST", f"/api/projects/{self.project_id}/agent",
                                          json={"query": random.choice(QUESTIONS)}) as response:
                if response.status_code >= 400:
                    await response.aread()
                    problem = _problem(response)
                else:
                    async for line in response.aiter_lines():
                        if line.strip() and json.loads(line).get("type") == "error":
                            problem = "flux : " + json.loads(line).get("detail", "")[:80]
        except httpx.HTTPError as error:
            problem = f"réseau : {type(error).__name__}"
        self.results.record("question à l'agent", time.perf_counter() - started, problem)

    async def run(self, deadline: float, agent_share: float) -> None:
        if not await self.start():
            return
        while time.monotonic() < deadline:
            draw = random.random()
            if draw < agent_share:
                await self.ask_agent()
            elif draw < agent_share + (1 - agent_share) / 2:
                await self.dashboard()
            else:
                await self.open_project()
            await asyncio.sleep(random.uniform(0.5, 2.0))  # une personne pressée : moins de 2 s entre deux clics
        await self.client.aclose()


async def _swarm(base_url: str, users: int, duration: float, ramp: float, agent_share: float) -> Results:
    results = Results()
    deadline = time.monotonic() + ramp + duration

    async def later(number: int) -> None:
        await asyncio.sleep(ramp * number / max(users, 1))  # arrivées étalées, comme un début de matinée
        await VirtualUser(number, base_url, results).run(deadline, agent_share)

    await asyncio.gather(*(later(number) for number in range(users)))
    return results


# --- Préparation, serveur, rapport -------------------------------------------------------------

def prepare_database(database_url: str, users: int) -> None:
    """Base dédiée : refus net si elle contient d'autres comptes que ceux du test."""
    with connect(database_url) as connection:
        init_schema(connection, EMBEDDING_DIM)
        others = connection.execute("SELECT count(*) FROM users WHERE email NOT LIKE %s",
                                    (f"%@{DOMAIN}",)).fetchone()[0]
        if others:
            raise SystemExit(f"Cette base contient {others} compte(s) réel(s) : le test de charge exige une base "
                             "dédiée (par exemple ao_charge), pour ne jamais toucher à vos données.")
        connection.execute("DELETE FROM users WHERE email LIKE %s", (f"%@{DOMAIN}",))
        connection.execute("DELETE FROM rate_limits")
        connection.commit()
        password_hash = accounts.hash_password(PASSWORD)  # un seul calcul (volontairement lent) pour tous
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO users (email, password_hash, terms_accepted_at) VALUES (%s, %s, now())",
                [(f"utilisateur-{number}@{DOMAIN}", password_hash) for number in range(users)])
        connection.commit()


def cleanup_database(database_url: str) -> None:
    with connect(database_url) as connection:
        connection.execute("DELETE FROM users WHERE email LIKE %s", (f"%@{DOMAIN}",))  # projets compris (cascade)
        connection.execute("DELETE FROM rate_limits")
        connection.commit()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start_server(database_url: str, ai_url: str, workers: int, port: int, log_file) -> subprocess.Popen:
    env = {**os.environ, "DATABASE_URL": database_url, "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).parents[1]), os.environ.get("PYTHONPATH")])),
           "LLM_PROVIDER": "compatible", "LLM_BASE_URL": ai_url, "LLM_MODEL": "faux-modele", "LLM_API_KEY": "",
           "LLM_FALLBACK_MODEL": "", "EMBEDDING_PROVIDER": "compatible", "EMBEDDING_BASE_URL": ai_url,
           "EMBEDDING_MODEL": "faux-embeddings", "EMBEDDING_DIM": str(EMBEDDING_DIM), "EMBEDDING_API_KEY": "",
           "PLICO_SECURE_COOKIES": "0", "PLICO_STORAGE": "local", "PLICO_PROXY_HOPS": "1",
           "PLICO_DAILY_AI_REQUESTS": "1000000", "SENTRY_DSN": ""}
    command = [sys.executable, "-m", "plico", "serve", "--host", "127.0.0.1", "--port", str(port),
               "--no-worker", "--proxy", "--workers", str(workers)]
    # Groupe de processus à part : à la fin, on arrête le serveur ET ses processus enfants.
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    server = subprocess.Popen(command, env=env, stdout=log_file, stderr=subprocess.STDOUT, **group)
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2).status_code == 200:
                return server
        except httpx.HTTPError:
            pass
        if server.poll() is not None:
            break
        time.sleep(0.5)
    stop_server(server)
    raise SystemExit("Le serveur de test n'a pas démarré : voir son journal ci-dessous.")


def stop_server(server: subprocess.Popen) -> None:
    """Arrête le serveur et TOUS ses processus : sous Windows, arrêter le seul parent d'uvicorn
    laisse ses enfants tourner, avec leurs connexions à la base (le premier essai en a laissé
    douze, jusqu'à saturer PostgreSQL)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(server.pid)], capture_output=True)
    else:
        import signal

        try:
            os.killpg(server.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        server.wait(timeout=15)
    except subprocess.TimeoutExpired:
        server.kill()


def report(results: Results, duration: float, fake: FakeAI, server_log: str) -> str:
    lines = [f"{'Action':<22}{'requêtes':>9}{'échecs':>8}{'médiane':>10}{'95 %':>9}{'max':>9}"]
    total = failed = 0
    for action, values in results.durations.items():
        failures = sum(results.failures[action].values())
        total, failed = total + len(values), failed + failures
        lines.append(f"{action:<22}{len(values):>9}{failures:>8}{percentile(values, .5):>9.2f}s"
                     f"{percentile(values, .95):>8.2f}s{max(values):>8.2f}s")
    lines.append(f"\n{total} requêtes en {duration:.0f} s ({total / max(duration, 1):.1f} par seconde), "
                 f"{failed} en échec ({100 * failed / max(total, 1):.1f} %).")
    lines.append(f"Faux fournisseur d'IA : {fake.calls} appels, au plus {fake.peak} en même temps.")
    slow = server_log.count(": lente,")
    errors = server_log.count(" : erreur 5")
    lines.append(f"Journal du serveur : {slow} requête(s) lente(s), {errors} erreur(s) serveur.")
    if any(results.failures.values()):
        lines.append("\nÉchecs, par cause :")
        for action, causes in results.failures.items():
            for cause, count in sorted(causes.items(), key=lambda item: -item[1]):
                lines.append(f"  {action} : {count} × {cause}")
    return "\n".join(lines)


def run(database_url: str, users: int, duration: float, ramp: float, workers: int, agent_share: float,
        ai_delay: float) -> str:
    prepare_database(database_url, users)
    fake = FakeAI(ai_delay)
    port = _free_port()
    log_path = Path(tempfile.gettempdir()) / f"plico-charge-{port}.log"
    with open(log_path, "w", encoding="utf-8", errors="replace") as log_file:
        server = start_server(database_url, fake.url, workers, port, log_file)
        try:
            print(f"Serveur de test : http://127.0.0.1:{port}, {workers} processus. "
                  f"{users} utilisateurs pendant {duration:.0f} s (arrivée étalée sur {ramp:.0f} s)…", flush=True)
            results = asyncio.run(_swarm(f"http://127.0.0.1:{port}", users, duration, ramp, agent_share))
        finally:
            stop_server(server)
            fake.stop()
            cleanup_database(database_url)
    server_log = log_path.read_text(encoding="utf-8", errors="replace")
    return report(results, ramp + duration, fake, server_log) + f"\nJournal complet du serveur : {log_path}"
