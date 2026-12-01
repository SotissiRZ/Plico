"""Actions avec validation humaine : l'agent propose, l'utilisateur décide, Plico applique.

C'est le principe du « human in the loop » (l'humain dans la boucle). Une IA peut se tromper :
une pièce oubliée, une date mal lue, une tâche en double. Pour une action qui modifie quelque
chose, on sépare donc trois rôles :

1. l'agent PROPOSE : son outil `proposer_taches` n'écrit qu'une proposition (table proposals),
   chaque élément avec ses passages sources et la vérification de ses dates et chiffres ;
2. l'utilisateur DÉCIDE : il voit la proposition, décoche ce qu'il ne veut pas, valide ou refuse ;
3. Plico APPLIQUE : seule la validation crée des tâches (table tasks), et une seule fois.

L'agent n'a aucun moyen d'écrire dans le suivi directement : la séparation est dans le code,
pas dans les consignes données au modèle.
"""
import re
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from plico.errors import AppError
from plico.fiche import verify_claim
from plico.retrieve import SearchResult

KINDS = {"piece": "Pièce à fournir", "echeance": "Échéance", "tache": "Tâche"}
PROPOSAL_STATUSES = ("en_attente", "validee", "refusee")
MAX_ITEMS = 40
MAX_LABEL_CHARS = 300
SOURCE_EXCERPT_CHARS = 600


class ProposalAlreadyDecided(AppError):
    status = 409


# --- Préparation d'une proposition (depuis l'agent) ---------------------------------------

def parse_due(value: str | None) -> datetime | None:
    """« 2026-12-15 » ou « 2026-12-15T10:00 » -> date avec fuseau (heure locale si absent)."""
    if not value:
        return None
    moment = datetime.fromisoformat(str(value).strip().replace(" ", "T"))
    return moment if moment.tzinfo else moment.astimezone()


def _claim(label: str, due: datetime | None) -> str:
    """Texte vérifié dans les sources : l'intitulé et la date (l'heure seulement si donnée)."""
    if due is None:
        return label
    when = f"{due:%d/%m/%Y}" + (f" {due:%H:%M}" if (due.hour, due.minute) != (0, 0) else "")
    return f"{label} {when}"


def _source(result: SearchResult) -> dict:
    content = result.content
    if len(content) > SOURCE_EXCERPT_CHARS:
        content = content[:SOURCE_EXCERPT_CHARS] + "…"
    return {"filename": result.filename, "page": result.page, "section": result.section,
            "content": content, "document_id": result.document_id}


def draft_items(raw_items: object, sources: list[SearchResult]) -> tuple[list[dict], list[str]]:
    """Éléments proposés par le modèle -> éléments vérifiés, et les erreurs à lui renvoyer.

    Rien n'est cru sur parole : type, intitulé, date et numéros de sources sont contrôlés, puis
    chaque date ou chiffre est recherché dans les passages cités (✓ vérifié, ⚠ à vérifier).
    """
    if not isinstance(raw_items, list) or not raw_items:
        return [], ["« taches » doit être une liste non vide."]
    items, errors = [], []
    for position, raw in enumerate(raw_items[:MAX_ITEMS], start=1):
        if not isinstance(raw, dict):
            errors.append(f"Élément {position} : objet attendu.")
            continue
        label = " ".join(str(raw.get("intitule") or "").split())[:MAX_LABEL_CHARS]
        kind = raw.get("type")
        if not label or kind not in KINDS:
            errors.append(f"Élément {position} : intitulé vide ou type inconnu ({kind}).")
            continue
        try:
            due = parse_due(raw.get("date"))
        except ValueError:
            errors.append(f"Élément {position} ({label}) : date illisible, format AAAA-MM-JJ ou AAAA-MM-JJTHH:MM.")
            continue
        if kind == "echeance" and due is None:
            errors.append(f"Élément {position} ({label}) : une échéance doit avoir une date.")
            continue
        cited = [n for n in raw.get("sources") or [] if isinstance(n, int)]
        verified = verify_claim(_claim(label, due), cited, sources)
        items.append({
            "label": label, "kind": kind, "due_at": due.isoformat() if due else None,
            "sources": [_source(sources[n - 1]) for n in verified["sources"]],
            "status": verified["status"],  # ok, warn, cited (rien à vérifier), uncited
            "problems": [c["text"] for c in verified["checks"] if c["status"] != "ok"],
        })
    if len(raw_items) > MAX_ITEMS:
        errors.append(f"Au plus {MAX_ITEMS} éléments par proposition : les suivants sont ignorés.")
    return items, errors


# --- Propositions ----------------------------------------------------------------------

_PROPOSAL_COLUMNS = "id, project_id, conversation_id, kind, title, items, status, accepted, created_at, decided_at"


def create_proposal(connection: psycopg.Connection, project_id: int, title: str, items: list[dict],
                    kind: str = "taches") -> dict:
    with connection.cursor(row_factory=dict_row) as cursor:
        proposal = cursor.execute(
            f"INSERT INTO proposals (project_id, kind, title, items) VALUES (%s, %s, %s, %s) "
            f"RETURNING {_PROPOSAL_COLUMNS}",
            (project_id, kind, title[:200], Jsonb(items)),
        ).fetchone()
    connection.commit()
    return proposal


def get_proposal(connection: psycopg.Connection, proposal_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_PROPOSAL_COLUMNS} FROM proposals WHERE id = %s",
                              (proposal_id,)).fetchone()


def list_proposals(connection: psycopg.Connection, project_id: int, status: str | None = None) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT {_PROPOSAL_COLUMNS} FROM proposals WHERE project_id = %s "
            "AND (%s::text IS NULL OR status = %s) ORDER BY id DESC",
            (project_id, status, status),
        ).fetchall()


def link_conversation(connection: psycopg.Connection, proposal_ids: list[int], conversation_id: int) -> None:
    """La conversation n'existe qu'une fois la réponse enregistrée : on y rattache ensuite."""
    if proposal_ids:
        connection.execute("UPDATE proposals SET conversation_id = %s WHERE id = ANY(%s)",
                           (conversation_id, proposal_ids))
        connection.commit()


def _key(kind: str, label: str) -> tuple[str, str]:
    return kind, re.sub(r"\s+", " ", label).strip().casefold()


def decide_proposal(connection: psycopg.Connection, proposal_id: int, accept: bool,
                    positions: list[int] | None = None) -> dict:
    """Valide (tout ou partie) ou refuse une proposition en attente. Une seule fois.

    Le verrou (FOR UPDATE) empêche deux clics simultanés de créer les tâches en double.
    """
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        proposal = cursor.execute(f"SELECT {_PROPOSAL_COLUMNS} FROM proposals WHERE id = %s FOR UPDATE",
                                  (proposal_id,)).fetchone()
        if proposal is None:
            raise AppError("Proposition introuvable.", 404)
        if proposal["status"] != "en_attente":
            raise ProposalAlreadyDecided("Cette proposition a déjà été traitée.")
        added, duplicates = 0, []
        if accept:
            count = len(proposal["items"])
            positions = list(range(count)) if positions is None else sorted(set(positions))
            if not positions or any(not 0 <= p < count for p in positions):
                raise AppError("Choisis au moins un élément de la proposition.", 422)
            rows = cursor.execute("SELECT kind, label FROM tasks WHERE project_id = %s",
                                  (proposal["project_id"],)).fetchall()
            existing = {_key(row["kind"], row["label"]) for row in rows}
            for position in positions:
                item = proposal["items"][position]
                key = _key(item["kind"], item["label"])
                if key in existing:  # déjà dans le suivi : on ne le duplique pas
                    duplicates.append(item["label"])
                    continue
                existing.add(key)
                cursor.execute(
                    "INSERT INTO tasks (project_id, kind, label, due_at, sources, proposal_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (proposal["project_id"], item["kind"], item["label"], item["due_at"],
                     Jsonb(item["sources"]), proposal_id))
                added += 1
        cursor.execute(
            "UPDATE proposals SET status = %s, accepted = %s, decided_at = now() WHERE id = %s",
            ("validee" if accept else "refusee", positions if accept else None, proposal_id))
    connection.commit()  # une transaction déjà ouverte n'aurait fait qu'un point de sauvegarde
    return {"proposal": get_proposal(connection, proposal_id), "added": added, "duplicates": duplicates}


# --- Suivi du projet -------------------------------------------------------------------

_TASK_COLUMNS = "id, project_id, kind, label, due_at, done, sources, proposal_id, created_at, done_at"
TASK_FIELDS = ("kind", "label", "due_at", "done")


def list_tasks(connection: psycopg.Connection, project_id: int) -> list[dict]:
    """Échéances par date d'abord, puis pièces et tâches dans l'ordre d'ajout."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE project_id = %s "
            "ORDER BY due_at IS NULL, due_at, id", (project_id,)).fetchall()


def get_task(connection: psycopg.Connection, task_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s", (task_id,)).fetchone()


def create_task(connection: psycopg.Connection, project_id: int, kind: str, label: str,
                due_at: datetime | None = None) -> dict:
    """Tâche ajoutée à la main : pas de proposition, pas de source."""
    with connection.cursor(row_factory=dict_row) as cursor:
        task = cursor.execute(
            f"INSERT INTO tasks (project_id, kind, label, due_at) VALUES (%s, %s, %s, %s) RETURNING {_TASK_COLUMNS}",
            (project_id, kind, label, due_at)).fetchone()
    connection.commit()
    return task


def update_task(connection: psycopg.Connection, task_id: int, **fields) -> dict | None:
    fields = {key: value for key, value in fields.items() if key in TASK_FIELDS}
    if fields:
        assignments = [f"{key} = %s" for key in fields]
        if "done" in fields:  # date de réalisation tenue à jour par la base
            assignments.append("done_at = CASE WHEN %s THEN coalesce(done_at, now()) END")
        values = [*fields.values()] + ([fields["done"]] if "done" in fields else [])
        connection.execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE id = %s", [*values, task_id])
        connection.commit()
    return get_task(connection, task_id)


def delete_task(connection: psycopg.Connection, task_id: int) -> bool:
    deleted = connection.execute("DELETE FROM tasks WHERE id = %s", (task_id,)).rowcount
    connection.commit()
    return deleted > 0


def upcoming(connection: psycopg.Connection, days: int = 30) -> list[dict]:
    """Rappels : échéances non faites de tous les projets, en retard ou dans les `days` jours."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT {', '.join('t.' + c for c in _TASK_COLUMNS.split(', '))}, p.name AS project_name "
            "FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE NOT t.done AND t.due_at IS NOT NULL AND t.due_at <= %s "
            "ORDER BY t.due_at", (datetime.now().astimezone() + timedelta(days=days),)).fetchall()


def follow_up_text(tasks: list[dict], proposals: list[dict]) -> str:
    """Le suivi tel que l'agent le lit (outil consulter_suivi)."""
    if not tasks and not proposals:
        return "Le suivi du projet est vide : aucune tâche, aucune proposition en attente."
    lines = [f"Suivi du projet ({sum(t['done'] for t in tasks)}/{len(tasks)} fait) :"]
    for task in tasks:
        when = f" — {task['due_at'].astimezone():%d/%m/%Y %H:%M}" if task["due_at"] else ""
        lines.append(f"- [{'fait' if task['done'] else 'à faire'}] {KINDS[task['kind']]} : {task['label']}{when}")
    for proposal in proposals:
        lines.append(f"Proposition en attente de validation : « {proposal['title']} » "
                     f"({len(proposal['items'])} éléments)")
    return "\n".join(lines)
