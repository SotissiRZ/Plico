import argparse
import getpass
import logging
import os
from pathlib import Path
from types import SimpleNamespace

from plico import accounts
from plico.agent import ProjectToolbox, run_agent, system_instruction
from plico.answer import answer_question
from plico.config import load_settings
from plico.conversation import HISTORY_TURNS, answer_in_conversation
from plico.db import (
    ROLES, check_index, connect, create_project, get_project, init_schema, list_projects, save_fiche,
)
from plico.errors import AppError, explain
from plico.fiche import build_fiche, fiche_as_text
from plico.ingest import ingest_pdf, reindex
from plico.providers import make_embedder, make_generator
from plico.retrieve import SearchResult, hybrid_search
from plico.verify import STATUS_LABELS, Check


def check_storage(settings) -> None:
    """Avant la mise en ligne : écrit, relit et efface un fichier d'essai ; dit comment partiront les e-mails."""
    import uuid

    from plico.backup import backup_storage
    from plico.storage import make_storage

    try:
        targets = [("Fichiers", make_storage(settings)), ("Sauvegardes", backup_storage(settings))]
    except ValueError as error:
        raise AppError(str(error)) from error
    for label, storage in targets:
        key = f"_essai/{uuid.uuid4().hex}.txt"
        storage.write(key, b"Plico")
        ok = storage.read(key) == b"Plico"
        storage.delete_prefix("_essai")  # le fichier d'essai, et son dossier en stockage local
        where = f"bucket {storage.bucket}" if storage.kind == "s3" else f"dossier {storage.root}"
        print(f"{label} : {'OK' if ok else 'ÉCHEC'} ({where})")
    mail = ("API de Brevo" if settings.brevo_api_key else f"SMTP {settings.smtp_host}" if settings.smtp_host
            else "écrits dans le journal (aucun service configuré)")
    print(f"E-mails : {mail}, expéditeur {settings.smtp_from}")


def pdf_paths(inputs: list[str]) -> list[Path]:
    paths: list[Path] = []
    for item in inputs:
        path = Path(item)
        paths.extend(sorted(path.glob("*.pdf")) if path.is_dir() else [path])
    return paths


def print_answer(answer) -> None:
    print(answer.text)
    if answer.cited:
        print("\nSources :")
        for number in answer.cited:
            source = answer.sources[number - 1]
            section = f" | {source.section}" if source.section else ""
            print(f"  [{number}] {source.filename}, page {source.page}{section}")
    if answer.checks:
        problems = [c for c in answer.checks if c.status != "ok"]
        print(f"\nChiffres et dates : {len(answer.checks) - len(problems)}"
              f"/{len(answer.checks)} vérifiés dans la source citée")
        for check in problems:
            where = f" (trouvé dans {check.found_in})" if check.found_in else ""
            print(f"  ⚠ « {check.text} » : {STATUS_LABELS[check.status]}{where}")


def agent_answer(connection, embedder, generator, project_id: int, question: str,
                 history: list[tuple[str, str]], document_id: int | None = None):
    """L'agent répond ; chaque étape s'affiche dès qu'elle commence, puis son résultat."""
    toolbox = ProjectToolbox(connection, project_id, embedder, document_id)
    system = system_instruction(get_project(connection, project_id), toolbox.documents, profile=toolbox.profile)
    for event in run_agent(question, history, generator, toolbox, system):
        if event["type"] == "note":
            print(f"  … {event['text']}")
        elif event["type"] == "step" and event["status"] == "running":
            print(f"  → {event['label']}", end="", flush=True)
        elif event["type"] == "step":
            mark = "✕" if event["status"] == "error" else "✓"
            print(f"  {mark} {event['summary']} ({event['seconds']:.1f} s)")
        elif event["type"] == "answer":
            return SimpleNamespace(
                text=event["answer"], cited=event["cited"],
                sources=[SearchResult(**source) for source in event["sources"]],
                checks=[Check(**check) for check in event["checks"]])
    raise RuntimeError("l'agent s'est arrêté sans réponse")


def chat_loop(connection, embedder, generator, project_id: int, k: int, agent: bool = False) -> None:
    """Conversation dans le terminal ; l'historique reste en mémoire (non enregistré)."""
    print("Conversation sur le projet" + (" avec l'agent" if agent else "")
          + ". Ligne vide ou Ctrl+C pour quitter.")
    history: list[tuple[str, str]] = []
    while True:
        try:
            question = input("\nToi : ").strip()
        except EOFError:
            return
        if not question:
            return
        try:
            if agent:  # l'agent lit l'historique lui-même : pas de reformulation préalable
                standalone = question
                answer = agent_answer(connection, embedder, generator, project_id, question,
                                      history[-HISTORY_TURNS:])
            else:
                standalone, answer = answer_in_conversation(
                    connection, question, history[-HISTORY_TURNS:], embedder, generator,
                    k, None, project_id,
                )
        except Exception as error:  # une erreur connue n'interrompt pas la conversation
            app_error = explain(error)
            if app_error is None:
                raise
            print(f"Erreur : {app_error}")
            continue
        if standalone != question:
            print(f"(compris comme : {standalone})")
        print()
        print_answer(answer)
        history.append((question, answer.text))


def main() -> None:
    try:
        run()
    except KeyboardInterrupt:
        raise SystemExit("Interrompu.") from None
    except Exception as error:
        app_error = explain(error)
        if app_error is None:
            raise  # bug : on garde la trace complète pour le corriger
        raise SystemExit(f"Erreur : {app_error}") from None


def run() -> None:
    parser = argparse.ArgumentParser(prog="plico")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="Crée ou met à jour les tables")
    admin = commands.add_parser("create-admin", help="Crée un compte administrateur (le premier reprend les projets existants)")
    admin.add_argument("email")
    reset = commands.add_parser("reset-password", help="Lien « nouveau mot de passe » pour un compte (sans e-mail)")
    unlock = commands.add_parser("disable-2fa", help="Retire la double authentification d'un compte (téléphone perdu)")
    unlock.add_argument("email")
    reset.add_argument("email")
    invite = commands.add_parser("invite", help="Crée un code d'invitation (inscription sur invitation)")
    invite.add_argument("--note", default="", help="Pour qui : « Cabinet X »")
    invite.add_argument("--days", type=int, default=accounts.INVITATION_DAYS, help="Durée de validité")
    commands.add_parser("projects", help="Liste les projets")
    new_project = commands.add_parser("project-create", help="Crée un projet")
    new_project.add_argument("name")
    new_project.add_argument("--role", choices=list(ROLES), default="soumissionnaire")
    new_project.add_argument("--market", choices=["public", "prive"], help="Type de marché")
    new_project.add_argument("--reference")
    new_project.add_argument("--organization", help="Maître d'ouvrage")
    new_project.add_argument("--owner", help="E-mail du compte propriétaire (par défaut : le premier administrateur)")
    ingest = commands.add_parser("ingest", help="Indexe des PDF ou un dossier dans un projet")
    ingest.add_argument("paths", nargs="+")
    ingest.add_argument("--project", type=int, required=True, help="Identifiant du projet")
    search = commands.add_parser("search", help="Cherche les passages pertinents")
    search.add_argument("query")
    search.add_argument("-k", type=int, default=5)
    search.add_argument("--document-id", type=int)
    search.add_argument("--project", type=int)
    ask = commands.add_parser("ask", help="Répond à une question en citant les sources")
    ask.add_argument("question")
    ask.add_argument("-k", type=int, default=8)
    ask.add_argument("--document-id", type=int)
    ask.add_argument("--project", type=int)
    agent = commands.add_parser("agent", help="L'agent cherche dans le dossier, étape par étape, puis répond")
    agent.add_argument("question")
    agent.add_argument("--project", type=int, required=True)
    agent.add_argument("--document-id", type=int)
    chat = commands.add_parser("chat", help="Conversation : enchaîne les questions sur un projet")
    chat.add_argument("--project", type=int, required=True)
    chat.add_argument("-k", type=int, default=8)
    chat.add_argument("--agent", action="store_true", help="Réponses par l'agent (étapes affichées)")
    commands.add_parser("reindex", help="Refait l'index avec le modèle d'embeddings configuré")
    fiche = commands.add_parser("fiche", help="Génère la fiche de synthèse d'un projet")
    fiche.add_argument("--project", type=int, required=True)
    serve = commands.add_parser("serve", help="Lance l'interface web")
    serve.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")),
                       help="Port d'écoute (par défaut : la variable PORT, fournie par Railway, sinon 8000)")
    serve.add_argument("--host", default="127.0.0.1",
                       help="0.0.0.0 pour l'ouvrir aux autres appareils (ou à un conteneur Docker)")
    serve.add_argument("--no-worker", action="store_true",
                       help="Sans worker intégré (en production, le worker tourne à part : plico worker)")
    serve.add_argument("--proxy", action="store_true",
                       help="Derrière un proxy HTTPS (Caddy) : adresse et protocole lus dans ses en-têtes")
    serve.add_argument("--workers", type=int, default=int(os.environ.get("PLICO_WEB_WORKERS", "1")),
                       help="Processus du serveur web (par défaut : la variable PLICO_WEB_WORKERS, sinon 1)")
    watch = commands.add_parser("veille", help="Collecte les avis en ligne et les trie (sinon : chaque matin)")
    watch.add_argument("--user", help="E-mail du compte à trier (par défaut : tous ceux qui ont activé la veille)")
    commands.add_parser("worker", help="Traitements en arrière-plan (import, fiche) et rappels par e-mail")
    commands.add_parser("secret-key", help="Génère une clé PLICO_SECRET_KEY (chiffrement des clés d'IA)")
    commands.add_parser("backup", help="Sauvegarde la base (pg_dump) dans le stockage des sauvegardes (R2 ou backups/)")
    commands.add_parser("check-storage", help="Vérifie le stockage des fichiers et l'envoi d'e-mails configurés")
    charge = commands.add_parser("load-test", help="Test de charge : utilisateurs simulés sur un serveur lancé pour l'occasion")
    charge.add_argument("--database-url", default=os.environ.get("LOADTEST_DATABASE_URL"),
                        help="Base DÉDIÉE au test (refusée si elle contient de vrais comptes)")
    charge.add_argument("--users", type=int, default=50, help="Utilisateurs simulés (par défaut 50)")
    charge.add_argument("--duration", type=float, default=60, help="Durée en secondes, après l'arrivée de tous (60)")
    charge.add_argument("--ramp", type=float, default=15, help="Arrivée des utilisateurs étalée sur ce temps (15 s)")
    charge.add_argument("--workers", type=int, default=2, help="Processus du serveur testé (2, comme l'image Docker)")
    charge.add_argument("--agent-share", type=float, default=0.2, help="Part des actions qui sont des questions à l'agent (0.2)")
    charge.add_argument("--ai-delay", type=float, default=8, help="Temps de réponse moyen du faux modèle d'IA (8 s)")
    args = parser.parse_args()

    if args.command == "secret-key":
        from plico.keys import new_secret_key

        print(f"PLICO_SECRET_KEY={new_secret_key()}")
        print("À mettre dans .env. Si elle change, les clés d'IA déjà enregistrées devront être ressaisies.")
        return
    if args.command == "backup":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s")
        from plico.backup import run_backup

        report = run_backup(load_settings())
        print(f"Sauvegarde enregistrée : {report['key']} ({report['size'] // 1024} Ko), "
              f"{report['removed']} ancienne(s) supprimée(s).")
        return
    if args.command == "check-storage":
        check_storage(load_settings())
        return
    if args.command == "load-test":
        from plico.loadtest import run as load_test

        if not args.database_url:
            raise AppError("Indiquez une base dédiée au test : --database-url ou LOADTEST_DATABASE_URL.")
        print(load_test(args.database_url, args.users, args.duration, args.ramp, args.workers,
                        args.agent_share, args.ai_delay))
        return
    if args.command == "veille":
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s - %(message)s")
        from plico import veille as watch_module
        from plico.web import create_app

        app = create_app()
        with connect(load_settings().database_url) as connection:
            user = accounts.find_user(connection, args.user) if args.user else None
            if args.user and user is None:
                raise AppError(f"Aucun compte pour {args.user}.")
            report = app.state.worker.run_veille(connection, user["id"] if user else None)
            print(f"Nouveaux avis : {report['added']} · avis notés : {report['scored']}")
            for source in watch_module.source_status(connection):
                print(f"  {source['label']} : {source['last_items']} nouveaux"
                      + (f" · erreur : {source['last_error']}" if source["last_error"] else "")
                      + (f" · dernier lu : {source['cursor']}" if source["cursor"] else ""))
            if user:
                for match in watch_module.matches(connection, user["id"])[:10]:
                    when = f"{match['deadline']:%d/%m/%Y}" if match["deadline"] else "date ?"
                    score = match["score"] if match["score"] is not None else "?"
                    print(f"\n[{score:>3}] {match['title'][:90]}")
                    print(f"      {match['country']} · {match['buyer'] or '?'} · limite {when}")
                    for reason in match["reasons"][:2]:
                        print(f"      + {reason}")
                    for blocker in match["blockers"][:2]:
                        print(f"      ! {blocker}")
                    print(f"      {match['url']}")
        return
    if args.command in ("serve", "worker"):
        import threading

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s")
        from plico.monitoring import init_sentry
        from plico.web import create_app

        if init_sentry(load_settings(), "worker" if args.command == "worker" else "web"):
            print("Suivi des erreurs : Sentry activé (SENTRY_DSN).")
        app = create_app(trust_proxy=getattr(args, "proxy", False))
        stop = threading.Event()
        if args.command == "worker":
            try:
                app.state.worker.run_forever(stop)
            except KeyboardInterrupt:
                stop.set()
            return
        import uvicorn

        if not args.no_worker:  # développement : une seule commande lance tout
            threading.Thread(target=app.state.worker.run_forever, args=(stop,), daemon=True).start()
        print(f"Interface : http://127.0.0.1:{args.port}")
        try:
            # Les en-têtes du proxy sont lus par Plico (TrustedProxy), pas par uvicorn : uvicorn
            # retiendrait l'adresse la plus à gauche de X-Forwarded-For, que le visiteur choisit.
            if args.command == "serve" and args.workers > 1:
                # Plusieurs processus : chacun construit sa propre application (create_app_from_env),
                # avec sa réserve de connexions ; les freins sensibles sont partagés dans la base.
                os.environ["PLICO_TRUST_PROXY"] = "1" if args.proxy else "0"
                uvicorn.run("plico.web:create_app_from_env", factory=True, workers=args.workers,
                            host=args.host, port=args.port, proxy_headers=False)
            else:
                uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False)
        finally:
            stop.set()
        return

    try:
        settings = load_settings()
    except ValueError as error:  # fournisseur inconnu, nombre mal écrit…
        raise AppError(str(error)) from error

    def build_generator():
        try:
            return make_generator(settings)
        except ValueError as error:  # clé ou modèle manquant
            raise AppError(str(error)) from error

    with connect(settings.database_url) as connection:
        if args.command == "init-db":
            applied = init_schema(connection, settings.embedding_dim)
            print(f"Migrations appliquées : {applied}" if applied else "Base déjà à jour.")
            return
        if args.command == "create-admin":
            password = getpass.getpass("Mot de passe (10 caractères au moins) : ")
            if password != getpass.getpass("Encore une fois : "):
                raise AppError("Les deux mots de passe sont différents.")
            first = accounts.count_users(connection) == 0
            user = accounts.create_user(connection, args.email, password, is_admin=True)
            print(f"Administrateur créé : {user['email']}")
            if first:  # les projets d'avant les comptes reviennent au premier administrateur
                print(f"{accounts.claim_orphans(connection, user['id'])} projet(s) existant(s) rattaché(s) à ce compte.")
            return
        if args.command == "reset-password":
            found = accounts.request_password_reset(connection, args.email)
            if found is None:
                raise AppError(f"Aucun compte pour {args.email} (ou trop de demandes dans l'heure).")
            print(f"Lien valable 1 heure, une seule fois : {settings.public_url}/#/reset/{found[1]}")
            print("À transmettre à la personne par un canal sûr.")
            return
        if args.command == "disable-2fa":
            from plico import twofactor

            user = accounts.find_user(connection, args.email)
            if user is None:
                raise AppError(f"Aucun compte pour {args.email}.")
            twofactor.disable(connection, user["id"])
            accounts.revoke_other_sessions(connection, user["id"], None)  # toutes ses sessions sont fermées
            accounts.audit(connection, "double_auth_retiree", user["id"], detail="depuis le serveur (plico disable-2fa)")
            print(f"Double authentification retirée pour {user['email']} ; ses sessions sont fermées.")
            print("Vérifiez d'abord qu'il s'agit bien de la personne. Elle pourra la réactiver dans « Mon compte ».")
            return
        if args.command == "invite":
            code, invitation = accounts.create_invitation(connection, None, args.note, args.days)
            print(f"Code d'invitation : {code}")
            print(f"Valable jusqu'au {invitation['expires_at']:%d/%m/%Y}, une seule fois. Il ne sera plus affiché.")
            return
        if args.command == "projects":
            for p in list_projects(connection):
                print(f"{p['id']:>4}  {p['name']}  [{p['role']}, {p['status']}]  "
                      f"{p['document_count']} document(s)")
            return
        if args.command == "project-create":
            owner = accounts.find_user(connection, args.owner) if args.owner else connection.execute(
                "SELECT id FROM users WHERE is_admin ORDER BY id LIMIT 1").fetchone()
            if args.owner and owner is None:
                raise AppError(f"Aucun compte pour {args.owner}.")
            project = create_project(
                connection, name=args.name, role=args.role, market_type=args.market,
                reference=args.reference, organization=args.organization,
                owner_id=(owner["id"] if isinstance(owner, dict) else owner[0]) if owner else None,
            )
            print(f"Projet {project['id']} créé : {project['name']}")
            return

        project_id = getattr(args, "project", None)
        if project_id is not None and get_project(connection, project_id) is None:
            raise AppError(f"Projet {args.project} introuvable : liste-les avec « projects ».")
        try:
            embedder = make_embedder(settings)
        except ValueError as error:  # clé absente
            raise AppError(str(error)) from error
        if args.command == "reindex":
            print(f"Ré-indexation avec {embedder.name} ({embedder.dimension} dimensions)…")
            print(f"{reindex(connection, embedder)} morceaux ré-indexés.")
            return
        if args.command != "ingest":  # l'import vérifie lui-même
            check_index(connection, embedder.name, embedder.dimension)
        if args.command == "ingest":
            failures = 0
            for path in pdf_paths(args.paths):
                try:
                    result = ingest_pdf(connection, path, embedder, args.project)
                except AppError as error:  # un fichier raté n'arrête pas les suivants
                    failures += 1
                    print(f"✕ {path.name} : {error}")
                    continue
                skipped = result["unreadable_pages"]
                print(
                    f"{result['filename']} : {result['pages']} pages "
                    f"({result['ocr_pages']} OCR), {result['chunks']} morceaux"
                    + (f" · ⚠ {skipped} page(s) scannée(s) non lue(s), OCR absent" if skipped else "")
                )
            if failures:
                raise SystemExit(f"{failures} fichier(s) non indexé(s).")
        elif args.command == "ask":
            generator = build_generator()
            print_answer(answer_question(
                connection, args.question, embedder, generator,
                args.k, args.document_id, args.project,
            ))
        elif args.command == "agent":
            generator = build_generator()
            print_answer(agent_answer(connection, embedder, generator, args.project, args.question,
                                      [], args.document_id))
        elif args.command == "chat":
            generator = build_generator()
            chat_loop(connection, embedder, generator, args.project, args.k, args.agent)
        elif args.command == "fiche":
            generator = build_generator()
            built = build_fiche(connection, args.project, embedder, generator)
            save_fiche(connection, args.project, built)
            print(fiche_as_text(built, get_project(connection, args.project)["market_type"]))
            print("\n✓ vérifié dans la source · ⚠ à vérifier · ? sans source")
        else:
            results = hybrid_search(
                connection, args.query, embedder.embed_query(args.query),
                args.k, args.document_id, args.project,
            )
            for number, result in enumerate(results, start=1):
                section = f" | {result.section}" if result.section else ""
                print(f"\n[{number}] {result.filename}, page {result.page}{section}")
                print(result.content)
