"""Actions avec validation humaine : l'agent propose, l'utilisateur décide, Plico applique.

C'est le principe du « human in the loop » (l'humain dans la boucle). Une IA peut se tromper :
une pièce oubliée, une date mal lue, une tâche en double. Pour une action qui modifie quelque
chose, on sépare donc trois rôles :

1. l'agent PROPOSE : ses outils (`proposer_taches`, `proposer_document`, `proposer_go_no_go`)
   n'écrivent qu'une proposition (table proposals), avec ses passages sources et la
   vérification de ses dates et chiffres ;
2. l'utilisateur DÉCIDE : il voit la proposition, la corrige (éléments décochés, texte
   modifié), puis valide ou refuse ; pour un go / no-go, c'est lui qui tranche ;
3. Plico APPLIQUE : seule la validation crée des tâches, enregistre un document ou change le
   statut du projet, et une seule fois.

L'agent n'a aucun moyen d'écrire dans le suivi directement : la séparation est dans le code,
pas dans les consignes données au modèle.
"""
import re
from dataclasses import asdict
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from plico.answer import CITATION_RE, cited_numbers
from plico.errors import AppError
from plico.fiche import verify_claim
from plico.retrieve import SearchResult
from plico.verify import verify_answer

KINDS = {"piece": "Pièce à fournir", "echeance": "Échéance", "tache": "Tâche"}
PROPOSAL_KINDS = {"taches": "Ajouts au suivi", "document": "Document", "go_no_go": "Analyse go / no-go"}
PROPOSAL_STATUSES = ("en_attente", "validee", "refusee")
MAX_ITEMS = 40
MAX_LABEL_CHARS = 300
SOURCE_EXCERPT_CHARS = 600

# Documents que l'agent sait préparer ; le rôle indique pour qui chacun a du sens.
DOCUMENT_TYPES = {
    "demande_eclaircissements": "Demande d'éclaircissements",
    "lettre_accompagnement": "Courrier d'accompagnement de l'offre",
    "memoire_technique": "Trame de mémoire technique",
    "reponse_candidats": "Réponse aux questions des candidats",
    "avis_rectificatif": "Avis rectificatif",
    "demande_complements": "Demande de compléments à un candidat",
    "lettre_notification": "Lettre de notification à l'attributaire",
    "lettre_rejet": "Lettre aux candidats non retenus",
    "courrier": "Autre courrier",
}
MAX_TITLE_CHARS = 200
MAX_DOCUMENT_CHARS = 20_000
# Ce que ni le dossier ni le profil de l'entreprise ne disent : l'agent l'écrit ainsi au lieu d'inventer.
PLACEHOLDER_RE = re.compile(r"\[à compléter[^\]]*\]", re.IGNORECASE)

# Go / no-go : appréciation de chaque critère, et recommandation (la décision reste humaine).
EVALUATIONS = {"favorable": "Favorable", "vigilance": "Vigilance", "bloquant": "Bloquant",
               "a_verifier": "À vérifier"}
RECOMMENDATIONS = {"go": "Répondre", "no_go": "Ne pas répondre", "a_approfondir": "À approfondir"}
DECISIONS = {"go": "Go : je réponds", "no_go": "No-go : je ne réponds pas"}
MAX_CRITERIA = 15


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


DOCUMENT_PROBLEMS = ("missing", "other")  # dans un courrier, une phrase sans [n] n'est pas une erreur


def _is_numbering(text: str, check) -> bool:
    """« 2. Pièces justificatives » : le 2 numérote une question, ce n'est pas une valeur à vérifier."""
    line_start = text.rfind("\n", 0, check.start) + 1
    return check.kind == "nombre" and not text[line_start:check.start].strip() and text[check.end:check.end + 1] in ".)"


def document_problems(item: dict) -> list[str]:
    """Valeurs du brouillon introuvables dans le passage cité (ou attribuées à une autre source)."""
    return [c["text"] for c in item["checks"] if c["status"] in DOCUMENT_PROBLEMS]


def draft_document(doc_type: object, title: object, content: object,
                   sources: list[SearchResult]) -> tuple[dict | None, list[str]]:
    """Brouillon proposé par le modèle -> brouillon vérifié (ou les erreurs à lui renvoyer).

    Comme une réponse : chaque chiffre et date du texte est recherché dans le passage cité.
    On compte aussi les « [à compléter : …] », que l'utilisateur devra remplir avant envoi.
    """
    if doc_type not in DOCUMENT_TYPES:
        return None, [f"Type de document inconnu ({doc_type}). Types : {', '.join(DOCUMENT_TYPES)}."]
    text = str(content or "").strip()
    if not text:
        return None, ["Le contenu du document est vide."]
    if len(text) > MAX_DOCUMENT_CHARS:
        return None, [f"Document trop long ({len(text)} caractères, {MAX_DOCUMENT_CHARS} au plus)."]
    checks = [c for c in verify_answer(text, sources) if not _is_numbering(text, c)]
    cited = cited_numbers(text, len(sources))
    return {
        "doc_type": doc_type,
        "title": " ".join(str(title or DOCUMENT_TYPES[doc_type]).split())[:MAX_TITLE_CHARS],
        "content": text,
        "sources": [{"number": n, **_source(sources[n - 1])} for n in cited],
        "checks": [asdict(c) for c in checks],
        "placeholders": len(PLACEHOLDER_RE.findall(text)),
    }, []


def draft_assessment(criteria: object, recommendation: object, summary: object,
                     sources: list[SearchResult]) -> tuple[dict | None, list[str]]:
    """Grille go / no-go proposée par le modèle -> grille vérifiée, critère par critère."""
    if recommendation not in RECOMMENDATIONS:
        return None, [f"Recommandation inconnue ({recommendation}) : go, no_go ou a_approfondir."]
    if not isinstance(criteria, list) or not criteria:
        return None, ["« criteres » doit être une liste non vide."]
    rows, errors = [], []
    for position, raw in enumerate(criteria[:MAX_CRITERIA], start=1):
        if not isinstance(raw, dict) or not str(raw.get("critere") or "").strip():
            errors.append(f"Critère {position} : nom manquant.")
            continue
        evaluation = raw.get("evaluation")
        if evaluation not in EVALUATIONS:
            errors.append(f"Critère {position} : appréciation inconnue ({evaluation}).")
            continue
        requirement = " ".join(str(raw.get("exigence") or "").split())[:MAX_LABEL_CHARS]
        cited = [n for n in raw.get("sources") or [] if isinstance(n, int)]
        verified = verify_claim(requirement, cited, sources) if requirement else {
            "sources": [], "checks": [], "status": "uncited"}
        rows.append({
            "criterion": " ".join(str(raw["critere"]).split())[:120],
            "requirement": requirement,
            "evaluation": evaluation,
            "comment": " ".join(str(raw.get("commentaire") or "").split())[:MAX_LABEL_CHARS],
            "sources": [_source(sources[n - 1]) for n in verified["sources"]],
            "status": verified["status"],
            "problems": [c["text"] for c in verified["checks"] if c["status"] != "ok"],
        })
    if not rows:
        return None, errors
    return {"criteria": rows, "recommendation": recommendation,
            "summary": " ".join(str(summary or "").split())[:1500]}, errors


# --- Propositions ----------------------------------------------------------------------

_PROPOSAL_COLUMNS = ("id, project_id, conversation_id, kind, title, items, status, accepted, outcome, "
                     "created_at, decided_at")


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
                    positions: list[int] | None = None, title: str | None = None,
                    content: str | None = None, decision: str | None = None, note: str | None = None) -> dict:
    """Valide ou refuse une proposition en attente. Une seule fois.

    Selon le type : tâches (tout ou partie, `positions`), document (texte éventuellement
    corrigé par l'utilisateur : `title`, `content`), go / no-go (`decision` de l'utilisateur).
    Le verrou (FOR UPDATE) empêche deux clics simultanés d'appliquer deux fois.
    """
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        proposal = cursor.execute(f"SELECT {_PROPOSAL_COLUMNS} FROM proposals WHERE id = %s FOR UPDATE",
                                  (proposal_id,)).fetchone()
        if proposal is None:
            raise AppError("Proposition introuvable.", 404)
        if proposal["status"] != "en_attente":
            raise ProposalAlreadyDecided("Cette proposition a déjà été traitée.")
        added, duplicates, outcome = 0, [], None
        if accept and proposal["kind"] == "document":
            outcome = _save_draft(cursor, proposal, title, content)
        elif accept and proposal["kind"] == "go_no_go":
            outcome = _record_decision(cursor, proposal, decision, note)
        elif accept:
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
            "UPDATE proposals SET status = %s, accepted = %s, outcome = %s, decided_at = now() WHERE id = %s",
            ("validee" if accept else "refusee",
             positions if accept and proposal["kind"] == "taches" else None,
             Jsonb(outcome) if outcome else None, proposal_id))
    connection.commit()  # une transaction déjà ouverte n'aurait fait qu'un point de sauvegarde
    return {"proposal": get_proposal(connection, proposal_id), "added": added, "duplicates": duplicates}


def _save_draft(cursor, proposal: dict, title: str | None, content: str | None) -> dict:
    """Document : enregistre le texte relu par l'utilisateur (sa version, s'il l'a modifiée)."""
    item = proposal["items"][0]
    text = (content if content is not None else item["content"]).strip()
    if not text:
        raise AppError("Le document est vide : rien à enregistrer.", 422)
    if len(text) > MAX_DOCUMENT_CHARS:
        raise AppError(f"Document trop long ({MAX_DOCUMENT_CHARS} caractères au plus).", 422)
    name = " ".join((title or item["title"]).split())[:MAX_TITLE_CHARS] or DOCUMENT_TYPES[item["doc_type"]]
    draft_id = cursor.execute(
        "INSERT INTO drafts (project_id, proposal_id, doc_type, title, content, sources) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (proposal["project_id"], proposal["id"], item["doc_type"], name, text, Jsonb(item["sources"])),
    ).fetchone()["id"]
    return {"draft_id": draft_id, "edited": text != item["content"]}


def _record_decision(cursor, proposal: dict, decision: str | None, note: str | None) -> dict:
    """Go / no-go : la décision est celle de l'utilisateur, pas la recommandation de l'agent.

    Un no-go passe le projet en « Abandonné » (statut d'un soumissionnaire)."""
    if decision not in DECISIONS:
        raise AppError("Choisis Go ou No-go.", 422)
    if decision == "no_go":
        cursor.execute("UPDATE projects SET status = 'abandonne', updated_at = now() "
                       "WHERE id = %s AND role = 'soumissionnaire'", (proposal["project_id"],))
    return {"decision": decision, "note": " ".join((note or "").split())[:1000],
            "followed_recommendation": decision == proposal["items"][0]["recommendation"]}


# --- Suivi du projet -------------------------------------------------------------------

_TASK_COLUMNS = ("id, project_id, kind, label, due_at, done, sources, proposal_id, created_at, done_at, "
                 "company_document_id, draft_id, attachment_name, validity_months, match_note, matched_by")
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


def upcoming(connection: psycopg.Connection, days: int = 30, owner_id: int | None = None) -> list[dict]:
    """Rappels : échéances non faites de tous les projets, en retard ou dans les `days` jours."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT {', '.join('t.' + c for c in _TASK_COLUMNS.split(', '))}, p.name AS project_name "
            "FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE NOT t.done AND t.due_at IS NOT NULL AND t.due_at <= %s "
            "AND (%s::bigint IS NULL OR p.owner_id = %s) ORDER BY t.due_at",
            (datetime.now().astimezone() + timedelta(days=days), owner_id, owner_id)).fetchall()


def follow_up_text(tasks: list[dict], proposals: list[dict], drafts: list[dict] = (),
                   decision: dict | None = None) -> str:
    """Le suivi tel que l'agent le lit (outil consulter_suivi)."""
    if not tasks and not proposals and not drafts and not decision:
        return "Le suivi du projet est vide : aucune tâche, aucun document, aucune proposition en attente."
    lines = [f"Suivi du projet ({sum(t['done'] for t in tasks)}/{len(tasks)} fait) :"]
    for task in tasks:
        when = f" — {task['due_at'].astimezone():%d/%m/%Y %H:%M}" if task["due_at"] else ""
        lines.append(f"- [{'fait' if task['done'] else 'à faire'}] {KINDS[task['kind']]} : {task['label']}{when}")
    for draft in drafts:
        lines.append(f"Document rédigé : « {draft['title']} » ({DOCUMENT_TYPES.get(draft['doc_type'], 'document')})")
    if decision:
        lines.append(f"Décision de l'utilisateur : {DECISIONS[decision['decision']]}")
    for proposal in proposals:
        kind = proposal.get("kind", "taches")
        what = f"{len(proposal['items'])} éléments" if kind == "taches" else PROPOSAL_KINDS[kind].lower()
        lines.append(f"Proposition en attente de validation : « {proposal['title']} » ({what})")
    return "\n".join(lines)


# --- Documents rédigés --------------------------------------------------------------------

_DRAFT_COLUMNS = "id, project_id, proposal_id, doc_type, title, content, sources, created_at, updated_at"


def list_drafts(connection: psycopg.Connection, project_id: int) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_DRAFT_COLUMNS} FROM drafts WHERE project_id = %s ORDER BY id DESC",
                              (project_id,)).fetchall()


def get_draft(connection: psycopg.Connection, draft_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT {_DRAFT_COLUMNS} FROM drafts WHERE id = %s", (draft_id,)).fetchone()


def update_draft(connection: psycopg.Connection, draft_id: int, title: str | None = None,
                 content: str | None = None) -> dict | None:
    fields = {key: value for key, value in (("title", title), ("content", content)) if value is not None}
    if fields:
        assignments = ", ".join(f"{key} = %s" for key in fields)
        connection.execute(f"UPDATE drafts SET {assignments}, updated_at = now() WHERE id = %s",
                           [*fields.values(), draft_id])
        connection.commit()
    return get_draft(connection, draft_id)


def delete_draft(connection: psycopg.Connection, draft_id: int) -> bool:
    deleted = connection.execute("DELETE FROM drafts WHERE id = %s", (draft_id,)).rowcount
    connection.commit()
    return deleted > 0


def latest_decision(connection: psycopg.Connection, project_id: int) -> dict | None:
    """Dernière décision go / no-go prise par l'utilisateur, avec la grille qui l'a préparée."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT {_PROPOSAL_COLUMNS} FROM proposals WHERE project_id = %s AND kind = 'go_no_go' "
            "AND status = 'validee' ORDER BY decided_at DESC LIMIT 1", (project_id,)).fetchone()


def clean_text(content: str) -> str:
    """Texte à envoyer : sans les citations [n], qui ne servent qu'à la relecture dans Plico."""
    # L'espace qui précède la citation part avec elle (« 10 heures [1]. » -> « 10 heures. ») ;
    # le reste de la ponctuation est intact (en français, « : » et « ? » gardent leur espace).
    return re.sub(r"[ \t]*" + CITATION_RE.pattern, "", content).strip()


# --- Mon entreprise : un profil par compte -----------------------------------------------------

PROFILE_FIELDS = ("name", "signatory", "description")
MAX_PROFILE_CHARS = 5000


def get_profile(connection: psycopg.Connection, user_id: int | None) -> dict:
    """« Mon entreprise » d'un compte (vide s'il n'est pas rempli)."""
    empty = {"name": None, "signatory": None, "description": None, "updated_at": None,
             "watch_enabled": False, "watch_countries": [], "watch_keywords": None, "watch_email": True}
    if user_id is None:
        return empty
    with connection.cursor(row_factory=dict_row) as cursor:
        profile = cursor.execute("SELECT name, signatory, description, updated_at, watch_enabled, watch_countries, "
                                 "watch_keywords, watch_email FROM profiles WHERE user_id = %s", (user_id,)).fetchone()
    return profile or empty


def save_watch(connection: psycopg.Connection, user_id: int, enabled: bool, countries: list[str],
               keywords: str | None, email: bool = True) -> dict:
    """Réglages de la veille : active ou non, pays visés, mots-clés, e-mail du matin."""
    connection.execute(
        "INSERT INTO profiles (user_id, watch_enabled, watch_countries, watch_keywords, watch_email) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id) DO UPDATE SET watch_enabled = EXCLUDED.watch_enabled, "
        "watch_countries = EXCLUDED.watch_countries, watch_keywords = EXCLUDED.watch_keywords, "
        "watch_email = EXCLUDED.watch_email, updated_at = now()",
        (user_id, enabled, countries, keywords or None, email))
    connection.commit()
    return get_profile(connection, user_id)


def save_profile(connection: psycopg.Connection, user_id: int, **fields) -> dict:
    values = [fields.get(key) or None for key in PROFILE_FIELDS]
    connection.execute(
        "INSERT INTO profiles (user_id, name, signatory, description) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (user_id) DO UPDATE SET name = EXCLUDED.name, signatory = EXCLUDED.signatory, "
        "description = EXCLUDED.description, updated_at = now()", [user_id, *values])
    connection.commit()
    return get_profile(connection, user_id)


def profile_text(profile: dict) -> str:
    """Le profil tel que l'agent le reçoit dans ses consignes ; vide s'il n'est pas rempli."""
    lines = [f"{label} : {profile[key]}" for key, label in
             (("name", "Nom"), ("signatory", "Signataire"), ("description", "Présentation")) if profile.get(key)]
    return "\n".join(lines)
