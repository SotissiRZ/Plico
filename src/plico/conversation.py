"""Conversation : comprendre une question de suite grâce à l'historique.

Le problème : la recherche ne connaît que la question qu'on lui donne. « Et pour le lot 2 ? »
ne contient ni « caution » ni « montant » : elle ne retrouverait rien d'utile.

La solution classique (« condensation » de la question) : avant de chercher, on demande au
modèle de réécrire la question pour qu'elle se comprenne seule, à l'aide de l'historique.
Cette question autonome sert ensuite à la recherche ET à la rédaction de la réponse.

L'historique sert seulement à COMPRENDRE la question, jamais de source pour répondre : les
faits viennent toujours des passages retrouvés, cités et vérifiés à chaque tour.
"""
import logging
import re

import psycopg

from plico.answer import CITATION_RE, Answer, Generator, answer_question
from plico.db import Borrow
from plico.embeddings import Embedder
from plico.errors import ServiceUnavailable

log = logging.getLogger(__name__)

HISTORY_TURNS = 3  # échanges précédents transmis : assez pour le contexte, sans diluer
ANSWER_EXCERPT_CHARS = 500  # le sujet d'une réponse suffit, pas tous ses détails
WRITTEN_MODES = ("ask", "agent")  # réponses rédigées ; « search » n'est qu'une liste de passages

CONDENSE_INSTRUCTION = """Tu reformules des questions, tu n'y réponds pas.
On te donne l'historique d'une conversation sur un dossier d'appel d'offres, puis une nouvelle question.
Réécris la nouvelle question pour qu'elle soit compréhensible seule, sans l'historique :
remplace les pronoms et les sous-entendus (« et pour le lot 2 ? », « et son montant ? », « détaille ») par ce qu'ils désignent.
N'ajoute aucune information qui ne figure ni dans l'historique ni dans la question.
Si la question se comprend déjà seule, recopie-la telle quelle.
Renvoie uniquement la question réécrite, sur une ligne, sans guillemets ni commentaire."""


def history_from_messages(messages: list[dict], turns: int = HISTORY_TURNS) -> list[tuple[str, str]]:
    """(question, réponse) des derniers échanges rédigés (réponse simple ou agent) ;
    les recherches brutes sont ignorées."""
    pairs = []
    for question, answer in zip(messages, messages[1:]):
        payload = answer.get("payload") or {}
        if question["role"] == "user" and answer["role"] == "assistant" and payload.get("mode") in WRITTEN_MODES:
            pairs.append((question["content"], answer["content"]))
    return pairs[-turns:]


def _excerpt(answer: str) -> str:
    text = CITATION_RE.sub("", answer).strip()
    return text if len(text) <= ANSWER_EXCERPT_CHARS else text[:ANSWER_EXCERPT_CHARS] + "…"


def build_condense_prompt(question: str, history: list[tuple[str, str]]) -> str:
    lines = []
    for previous_question, previous_answer in history:
        lines.append(f"Utilisateur : {previous_question}")
        lines.append(f"Assistant : {_excerpt(previous_answer)}")
    return "Historique :\n" + "\n".join(lines) + f"\n\nNouvelle question : {question}"


def condense_question(question: str, history: list[tuple[str, str]], generator: Generator) -> str:
    """Question autonome à partir de la question de suite ; inchangée s'il n'y a pas d'historique."""
    if not history:
        return question
    try:
        rewritten = generator.generate(CONDENSE_INSTRUCTION, build_condense_prompt(question, history))
    except ServiceUnavailable as error:
        # Plan B sans IA : la question précédente apporte au moins le sujet à la recherche.
        log.warning("Reformulation impossible (%s) : question précédente ajoutée", error)
        return f"{history[-1][0]} {question}"
    lines = [line for line in (rewritten or "").strip().splitlines() if line.strip()]
    rewritten = re.sub(r'^(question\s*(autonome|réécrite)?\s*:\s*)', "", lines[0], flags=re.I) if lines else ""
    rewritten = rewritten.strip().strip("«»\"' ").strip()
    # Garde-fou : une sortie vide ou démesurée n'est pas une reformulation.
    if not rewritten or len(rewritten) > 3 * len(question) + 300:
        return question
    return rewritten


def answer_in_conversation(
    connection: "psycopg.Connection | Borrow",
    question: str,
    history: list[tuple[str, str]],
    embedder: Embedder,
    generator: Generator,
    limit: int = 8,
    document_id: int | None = None,
    project_id: int | None = None,
) -> tuple[str, Answer]:
    """Reformule la question si besoin, puis répond comme d'habitude (recherche, citations,
    vérification) à partir de la question autonome. Renvoie (question autonome, réponse)."""
    standalone = condense_question(question, history, generator)
    answer = answer_question(
        connection, standalone, embedder, generator, limit, document_id, project_id
    )
    return standalone, answer
