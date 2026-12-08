"""Stockage PostgreSQL : projets, documents, morceaux (vecteurs pgvector + plein texte)."""
import hashlib
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout
from pgvector import Vector
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from plico.chunking import Chunk
from plico.errors import AppError

# Un projet = un appel d'offres, vu du côté de celui qui y répond ou de celui qui le publie.
ROLES = {
    "soumissionnaire": "Je réponds à cet appel d'offres",
    "acheteur": "Je publie cet appel d'offres ou j'analyse les offres",
}
STATUSES = {
    "soumissionnaire": ["en_preparation", "soumis", "gagne", "perdu", "abandonne"],
    "acheteur": ["en_redaction", "publie", "analyse_des_offres", "attribue", "annule"],
}
# Type de marché : null = à déterminer (la fiche de synthèse le détecte dans les documents).
MARKET_TYPES = {"public": "Marché public", "prive": "Marché privé"}
PROJECT_FIELDS = (
    "name", "role", "status", "market_type", "reference", "organization", "deadline", "notes",
)
CREATE_FIELDS = (*PROJECT_FIELDS, "owner_id")  # le propriétaire est fixé à la création, jamais modifié
CONNECT_TIMEOUT_SECONDS = 5


def _prepare(connection: psycopg.Connection) -> None:
    """Réglages d'une connexion, faits une fois à son ouverture (et non à chaque requête)."""
    connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # Filtrer par projet après une recherche HNSW peut laisser trop peu de résultats :
    # le parcours itératif (pgvector >= 0.8) continue jusqu'à en trouver assez.
    connection.execute("SET hnsw.iterative_scan = relaxed_order")
    connection.commit()
    register_vector(connection)


def connect(database_url: str) -> psycopg.Connection:
    """Une connexion à part (ligne de commande, worker, tests). Le serveur web passe par pool()."""
    # Sans délai maximal, une base arrêtée peut bloquer plus de 40 s sous Windows.
    connection = psycopg.connect(database_url, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    _prepare(connection)
    return connection


# --- Réserve de connexions du serveur web ---------------------------------------------
# Ouvrir une connexion coûte plusieurs allers-retours (et le chiffrement TLS en ligne) : le serveur
# garde ses connexions ouvertes et les prête à chaque requête. Une seule réserve par base et par
# processus, ouverte à la première requête : une page qui n'interroge pas la base n'en a pas besoin.
_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()
POOL_WAIT_SECONDS = 10  # au-delà, la requête échoue avec un message clair (PoolTimeout -> 503)


def pool(database_url: str, max_size: int = 20) -> ConnectionPool:
    with _pools_lock:
        existing = _pools.get(database_url)
        if existing is None or existing.closed:
            existing = _pools[database_url] = ConnectionPool(
                database_url, min_size=1, max_size=max(1, max_size), open=False,
                kwargs={"connect_timeout": CONNECT_TIMEOUT_SECONDS}, configure=_prepare,
                # Connexion vérifiée avant d'être prêtée : une base redémarrée ne renvoie pas d'erreur.
                check=ConnectionPool.check_connection,
                timeout=POOL_WAIT_SECONDS, max_idle=300, name="plico")
            existing.open(wait=False)
        return existing


Borrow = Callable[[], AbstractContextManager[psycopg.Connection]]


def borrower(source: "psycopg.Connection | Borrow") -> Borrow:
    """Une connexion, ou une fonction qui en prête une : toujours une fonction qui en prête une.

    Les traitements qui attendent l'IA (agent, question) empruntent la connexion le temps d'une
    lecture ou d'une écriture, et la rendent pendant que le modèle réfléchit (plusieurs secondes) :
    sinon quelques dizaines de conversations simultanées occupent toute la réserve du serveur, et
    les autres pages attendent. Une connexion simple (tests, ligne de commande) sert telle quelle."""
    if isinstance(source, psycopg.Connection):
        return lambda: nullcontext(source)
    return source


@contextmanager
def pooled(database_url: str, max_size: int = 20) -> Iterator[psycopg.Connection]:
    """Une connexion de la réserve, rendue à la fin (validée si tout s'est bien passé, annulée sinon).

    Si aucune ne se libère à temps, on distingue l'affluence (PoolTimeout : « très sollicité »)
    d'une base arrêtée (erreur de connexion : « la base ne répond pas »)."""
    try:
        borrowed = pool(database_url, max_size).connection()
        connection = borrowed.__enter__()
    except PoolTimeout:
        psycopg.connect(database_url, connect_timeout=CONNECT_TIMEOUT_SECONDS).close()  # lève si la base est arrêtée
        raise
    try:
        yield connection
    except BaseException as error:
        borrowed.__exit__(type(error), error, error.__traceback__)
        raise
    borrowed.__exit__(None, None, None)


def close_pools() -> None:
    """Ferme les réserves (arrêt du serveur ; tests, quand la base est reconstruite)."""
    with _pools_lock:
        for existing in _pools.values():
            existing.close()
        _pools.clear()


# --- Migrations ------------------------------------------------------------------
# Chaque migration s'exécute une seule fois, dans l'ordre ; la table schema_migrations
# retient lesquelles sont passées. On n'édite jamais une migration publiée : on en ajoute.

def _migration_1(dimension: int) -> str:
    return f"""
    CREATE TABLE IF NOT EXISTS documents (
        id BIGSERIAL PRIMARY KEY,
        filename TEXT NOT NULL,
        sha256 TEXT NOT NULL UNIQUE,
        page_count INT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS chunks (
        id BIGSERIAL PRIMARY KEY,
        document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        page INT NOT NULL,
        section TEXT,
        chunk_index INT NOT NULL,
        content TEXT NOT NULL,
        embedding VECTOR({int(dimension)}) NOT NULL,
        search_vector TSVECTOR GENERATED ALWAYS AS (to_tsvector('french', content)) STORED
    );
    CREATE INDEX IF NOT EXISTS chunks_embedding_idx
        ON chunks USING hnsw (embedding vector_cosine_ops);
    CREATE INDEX IF NOT EXISTS chunks_search_idx ON chunks USING gin (search_vector);
    CREATE INDEX IF NOT EXISTS chunks_document_idx ON chunks (document_id);
    """


MIGRATION_2_PROJECTS = """
CREATE TABLE projects (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'soumissionnaire',
    status TEXT NOT NULL DEFAULT 'en_preparation',
    reference TEXT,
    organization TEXT,
    deadline TIMESTAMPTZ,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE documents ADD COLUMN project_id BIGINT REFERENCES projects(id) ON DELETE CASCADE;
-- Les documents indexés avant l'arrivée des projets sont rangés dans un projet commun.
WITH orphan AS (
    INSERT INTO projects (name, notes)
    SELECT 'Documents importés', 'Documents ajoutés avant la création des projets.'
    WHERE EXISTS (SELECT 1 FROM documents)
    RETURNING id
)
UPDATE documents SET project_id = (SELECT id FROM orphan);
ALTER TABLE documents ALTER COLUMN project_id SET NOT NULL;
-- Le même PDF peut appartenir à deux projets, mais une seule fois par projet.
ALTER TABLE documents DROP CONSTRAINT documents_sha256_key;
CREATE UNIQUE INDEX documents_project_sha256_idx ON documents (project_id, sha256);
"""


MIGRATION_3_CONVERSATIONS = """
CREATE TABLE conversations (
    id BIGSERIAL PRIMARY KEY,
    project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX conversations_project_idx ON conversations (project_id, updated_at DESC);
CREATE TABLE messages (
    id BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    -- Pour l'assistant : la réponse complète (sources, citations, vérifications),
    -- pour pouvoir réafficher la conversation telle qu'elle a été vue.
    payload JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX messages_conversation_idx ON messages (conversation_id, id);
"""


MIGRATION_4_FICHES = """
-- Une fiche par projet (la dernière générée). document_ids permet de savoir si des
-- documents ont été ajoutés ou retirés depuis : la fiche est alors à mettre à jour.
CREATE TABLE fiches (
    project_id BIGINT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    fields JSONB NOT NULL,
    sources JSONB NOT NULL,
    document_ids BIGINT[] NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


MIGRATION_5_MARKET_TYPE = """
ALTER TABLE projects ADD COLUMN market_type TEXT CHECK (market_type IN ('public', 'prive'));
"""


MIGRATION_6_INDEX_AND_READING = """
-- Le modèle d'embeddings qui a indexé la base : des vecteurs de deux modèles différents ne
-- sont pas comparables, on refuse donc de chercher avec un autre modèle (voir `reindex`).
CREATE TABLE index_info (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    embedding_model TEXT NOT NULL,
    dimension INT NOT NULL
);
-- Fiche : lecture intégrale du dossier ou passages les plus pertinents, et combien.
ALTER TABLE fiches ADD COLUMN method TEXT NOT NULL DEFAULT 'recherche';
ALTER TABLE fiches ADD COLUMN passages_read INT;
"""


MIGRATION_7_ACTIONS = """
-- Actions avec validation humaine : l'agent ne peut écrire QUE des propositions ;
-- seule la validation par l'utilisateur crée des tâches (plico/actions.py).
CREATE TABLE proposals (
    id BIGSERIAL PRIMARY KEY,
    project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    items JSONB NOT NULL,  -- éléments proposés, avec leurs sources et leur vérification
    status TEXT NOT NULL DEFAULT 'en_attente' CHECK (status IN ('en_attente', 'validee', 'refusee')),
    accepted INT[],  -- positions des éléments retenus par l'utilisateur
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at TIMESTAMPTZ
);
CREATE INDEX proposals_project_idx ON proposals (project_id, status);
-- Suivi du projet : pièces à fournir, échéances, autres tâches.
CREATE TABLE tasks (
    id BIGSERIAL PRIMARY KEY,
    project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('piece', 'echeance', 'tache')),
    label TEXT NOT NULL,
    due_at TIMESTAMPTZ,
    done BOOLEAN NOT NULL DEFAULT false,
    sources JSONB NOT NULL DEFAULT '[]',  -- passages qui justifient la tâche
    proposal_id BIGINT REFERENCES proposals(id) ON DELETE SET NULL,  -- null : ajoutée à la main
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    done_at TIMESTAMPTZ
);
CREATE INDEX tasks_project_idx ON tasks (project_id, done, due_at);
CREATE INDEX tasks_upcoming_idx ON tasks (due_at) WHERE NOT done AND due_at IS NOT NULL;
"""


MIGRATION_8_DOCUMENTS_AND_DECISIONS = """
-- Ce que l'utilisateur a décidé en validant : document enregistré, décision go / no-go.
ALTER TABLE proposals ADD COLUMN outcome JSONB;
-- Documents rédigés par l'agent, relus (et modifiés si besoin) puis enregistrés par l'utilisateur.
CREATE TABLE drafts (
    id BIGSERIAL PRIMARY KEY,
    project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    proposal_id BIGINT REFERENCES proposals(id) ON DELETE SET NULL,
    doc_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    sources JSONB NOT NULL DEFAULT '[]',  -- passages cités [n] dans le brouillon
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX drafts_project_idx ON drafts (project_id, id DESC);
-- Mon entreprise : ce que l'agent sait de l'utilisateur (un seul profil tant qu'il n'y a pas de comptes).
CREATE TABLE company_profile (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    name TEXT,
    signatory TEXT,
    description TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


MIGRATION_9_ACCOUNTS = """
-- Comptes : chaque projet appartient à un utilisateur, qui seul peut le voir.
CREATE TABLE users (
    id BIGSERIAL PRIMARY KEY,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL,  -- scrypt avec sel : le mot de passe n'est jamais stocké
    is_admin BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX users_email_idx ON users (lower(email));
-- Sessions : seul le haché du jeton est gardé ; le jeton lui-même n'existe que dans le cookie.
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX sessions_user_idx ON sessions (user_id);
-- Bêta sur invitation : un code par personne, à usage unique, montré une seule fois.
CREATE TABLE invitations (
    id BIGSERIAL PRIMARY KEY,
    code_hash TEXT NOT NULL UNIQUE,
    note TEXT,
    created_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    used_at TIMESTAMPTZ
);
-- NULL : projet créé avant les comptes, rattaché au premier administrateur (plico create-admin).
ALTER TABLE projects ADD COLUMN owner_id BIGINT REFERENCES users(id) ON DELETE CASCADE;
CREATE INDEX projects_owner_idx ON projects (owner_id, updated_at DESC);
-- « Mon entreprise », un profil par compte (company_profile, l'ancien profil unique, est repris
-- par le premier administrateur).
CREATE TABLE profiles (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    name TEXT,
    signatory TEXT,
    description TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Consommation, pour les quotas : requêtes à l'IA et pages importées.
CREATE TABLE usage_events (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('ia', 'pages')),
    units INT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX usage_events_user_idx ON usage_events (user_id, kind, created_at);
"""


MIGRATION_10_JOBS_KEYS_REMINDERS = """
-- File de tâches : les traitements longs (import et OCR, fiche) tournent dans un worker, pas
-- dans la requête web. La file est une table : pas besoin d'un autre service (Redis…).
CREATE TABLE jobs (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    project_id BIGINT REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    result JSONB,
    error TEXT,  -- message pour l'utilisateur (jamais une trace technique)
    attempts INT NOT NULL DEFAULT 0,
    run_after TIMESTAMPTZ NOT NULL DEFAULT now(),  -- nouvel essai différé après une panne passagère
    locked_until TIMESTAMPTZ,  -- au-delà, le worker qui la traitait est mort : elle est reprise
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
CREATE INDEX jobs_queue_idx ON jobs (run_after) WHERE status IN ('queued', 'running');
-- Clé d'IA personnelle (chiffrée avec PLICO_SECRET_KEY) et rappels par e-mail.
ALTER TABLE users ADD COLUMN llm_provider TEXT;
ALTER TABLE users ADD COLUMN llm_model TEXT;
ALTER TABLE users ADD COLUMN llm_key_encrypted TEXT;
ALTER TABLE users ADD COLUMN llm_key_last4 TEXT;  -- pour l'affichage seulement
ALTER TABLE users ADD COLUMN email_reminders BOOLEAN NOT NULL DEFAULT true;
-- Un récapitulatif par compte et par jour, au plus.
CREATE TABLE reminder_log (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    day DATE NOT NULL,
    items INT NOT NULL,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day)
);
"""


MIGRATION_11_PASSWORD_RESET = """
-- Mot de passe oublié : un lien par e-mail, valable 1 heure, utilisable une fois. Seul le haché
-- du jeton est gardé, comme pour les sessions.
CREATE TABLE password_resets (
    token_hash TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ
);
CREATE INDEX password_resets_user_idx ON password_resets (user_id, created_at);
"""


def _migration_12(dimension: int) -> str:
    return f"""
    -- Veille : avis d'appels d'offres collectés en ligne, communs à tous les comptes.
    CREATE TABLE notices (
        id BIGSERIAL PRIMARY KEY,
        source TEXT NOT NULL,          -- banque_mondiale, dgcmef_bf…
        external_id TEXT NOT NULL,     -- identifiant chez la source : jamais deux fois le même avis
        title TEXT NOT NULL,
        buyer TEXT,
        country TEXT,
        notice_type TEXT,
        reference TEXT,
        published_on DATE,
        deadline TIMESTAMPTZ,
        url TEXT,
        page INT,                      -- page du bulletin PDF, s'il y a lieu
        summary TEXT NOT NULL,         -- texte qui sert au tri (et que lit le modèle)
        verified BOOLEAN NOT NULL DEFAULT true,  -- référence et date retrouvées dans la source
        embedding VECTOR({int(dimension)}),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (source, external_id)
    );
    CREATE INDEX notices_recent_idx ON notices (created_at DESC);
    -- Où en est chaque source (dernier passage, dernier bulletin lu, dernière erreur).
    CREATE TABLE source_state (
        source TEXT PRIMARY KEY,
        cursor TEXT,
        last_run_at TIMESTAMPTZ,
        last_items INT,
        last_error TEXT
    );
    -- Résultat du tri pour un compte : note, raisons et points bloquants donnés par le modèle.
    CREATE TABLE notice_matches (
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        notice_id BIGINT NOT NULL REFERENCES notices(id) ON DELETE CASCADE,
        similarity REAL NOT NULL,      -- proximité de sens avec le profil (première étape, sans IA)
        score INT,                     -- note du modèle sur 100 (seconde étape)
        reasons JSONB NOT NULL DEFAULT '[]',
        blockers JSONB NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        dismissed BOOLEAN NOT NULL DEFAULT false,
        PRIMARY KEY (user_id, notice_id)
    );
    CREATE INDEX notice_matches_user_idx ON notice_matches (user_id, created_at DESC);
    -- Réglages de veille, dans « Mon entreprise ».
    ALTER TABLE profiles ADD COLUMN watch_enabled BOOLEAN NOT NULL DEFAULT false;
    ALTER TABLE profiles ADD COLUMN watch_countries TEXT[] NOT NULL DEFAULT '{{}}';
    ALTER TABLE profiles ADD COLUMN watch_keywords TEXT;
    """


MIGRATION_13_WATCH_DIGEST_AND_PROJECTS = """
-- E-mail du matin : les meilleurs nouveaux avis, une seule fois chacun.
ALTER TABLE profiles ADD COLUMN watch_email BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE notice_matches ADD COLUMN notified_at TIMESTAMPTZ;
-- « Créer le projet » depuis un avis : le projet créé, pour l'ouvrir au lieu d'en refaire un.
ALTER TABLE notice_matches ADD COLUMN project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL;
"""


MIGRATION_14_BID_DOSSIER = """
-- « Mes pièces » : documents permanents de l'entreprise, réutilisés d'un appel d'offres à l'autre.
CREATE TABLE company_documents (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    filename TEXT NOT NULL,       -- nom d'origine
    stored_name TEXT NOT NULL,    -- nom sur le disque (unique)
    size INT NOT NULL,
    issued_on DATE,               -- date de délivrance
    expires_on DATE,              -- date d'expiration, si la pièce en a une
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX company_documents_user_idx ON company_documents (user_id, kind);
-- Dossier de réponse : ce qui fournit chaque pièce de la checklist.
ALTER TABLE tasks ADD COLUMN company_document_id BIGINT REFERENCES company_documents(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN draft_id BIGINT REFERENCES drafts(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN attachment_name TEXT;  -- fichier propre à ce marché (offre signée…)
ALTER TABLE tasks ADD COLUMN validity_months INT;   -- « datant de moins de N mois », lu dans l'exigence
ALTER TABLE tasks ADD COLUMN match_note TEXT;
ALTER TABLE tasks ADD COLUMN matched_by TEXT CHECK (matched_by IN ('ia', 'utilisateur'));
-- Dépôt : déclaré par l'utilisateur (Plico ne dépose jamais lui-même).
ALTER TABLE projects ADD COLUMN submitted_at TIMESTAMPTZ;
"""


MIGRATION_15_SEVERAL_DOCUMENTS_PER_PIECE = """
-- Une pièce exigée peut demander plusieurs documents (« trois attestations de bonne exécution ») :
-- une ligne par document fourni, au lieu d'une seule colonne par tâche.
CREATE TABLE task_providers (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    company_document_id BIGINT REFERENCES company_documents(id) ON DELETE CASCADE,
    draft_id BIGINT REFERENCES drafts(id) ON DELETE CASCADE,
    attachment_name TEXT,  -- fichier propre à ce marché
    matched_by TEXT NOT NULL DEFAULT 'utilisateur' CHECK (matched_by IN ('ia', 'utilisateur')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (num_nonnulls(company_document_id, draft_id, attachment_name) = 1)
);
CREATE INDEX task_providers_task_idx ON task_providers (task_id, id);
-- Les choix déjà faits sont repris (un seul par tâche jusqu'ici).
INSERT INTO task_providers (task_id, company_document_id, draft_id, attachment_name, matched_by)
SELECT id, company_document_id,
       CASE WHEN company_document_id IS NULL THEN draft_id END,
       CASE WHEN company_document_id IS NULL AND draft_id IS NULL THEN attachment_name END,
       coalesce(matched_by, 'utilisateur')
FROM tasks WHERE company_document_id IS NOT NULL OR draft_id IS NOT NULL OR attachment_name IS NOT NULL;
ALTER TABLE tasks DROP COLUMN company_document_id;
ALTER TABLE tasks DROP COLUMN draft_id;
ALTER TABLE tasks DROP COLUMN attachment_name;
ALTER TABLE tasks DROP COLUMN matched_by;
-- Nombre de documents exigés, s'il est corrigé à la main (sinon : lu dans l'intitulé).
ALTER TABLE tasks ADD COLUMN required_count INT CHECK (required_count BETWEEN 1 AND 20);
"""


MIGRATION_16_EMAIL_ALERTS = """
-- Alertes e-mail des portails : avis privés (venus des alertes d'UN compte), visibles de lui seul.
ALTER TABLE notices ADD COLUMN owner_id BIGINT REFERENCES users(id) ON DELETE CASCADE;  -- NULL : avis public
ALTER TABLE notices ADD COLUMN sender TEXT;  -- expéditeur de l'alerte, affiché avec l'avis
-- Adresse d'alertes propre à chaque compte : alertes+<code>@domaine (code aléatoire).
ALTER TABLE profiles ADD COLUMN alert_token TEXT UNIQUE;
-- Alertes reçues (ou collées) : pour ne pas les lire deux fois, et pour les montrer à l'utilisateur.
CREATE TABLE alert_emails (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL,
    sender TEXT,
    subject TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    notices INT NOT NULL DEFAULT 0,
    error TEXT,
    UNIQUE (user_id, message_id)
);
CREATE INDEX alert_emails_user_idx ON alert_emails (user_id, received_at DESC);
"""


MIGRATION_17_ACCOUNT_SECURITY = """
-- Comptes : désactivation par l'administrateur, acceptation des conditions d'utilisation.
ALTER TABLE users ADD COLUMN disabled_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN terms_accepted_at TIMESTAMPTZ;
-- Sessions : appareil et dernière activité, pour que chacun voie où son compte est ouvert.
ALTER TABLE sessions ADD COLUMN id BIGSERIAL;
ALTER TABLE sessions ADD COLUMN user_agent TEXT;
ALTER TABLE sessions ADD COLUMN ip TEXT;
ALTER TABLE sessions ADD COLUMN last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE UNIQUE INDEX sessions_id_idx ON sessions (id);
-- Journal de sécurité : connexions, échecs, mots de passe, actions de l'administrateur.
CREATE TABLE audit_log (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    actor_id BIGINT REFERENCES users(id) ON DELETE SET NULL,  -- qui a agi (l'administrateur, s'il y a lieu)
    event TEXT NOT NULL,
    detail TEXT,
    ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX audit_log_recent_idx ON audit_log (created_at DESC);
CREATE INDEX audit_log_user_idx ON audit_log (user_id, created_at DESC);
"""


MIGRATION_18_ACCESS_REQUESTS = """
-- Demandes d'accès envoyées depuis la page d'accueil (bêta sur invitation).
CREATE TABLE access_requests (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,           -- en minuscules
    organization TEXT,
    profile TEXT NOT NULL CHECK (profile IN ('entreprise', 'acheteur', 'autre')),
    country TEXT,
    message TEXT,
    ip TEXT,
    status TEXT NOT NULL DEFAULT 'nouvelle' CHECK (status IN ('nouvelle', 'invitee', 'refusee')),
    invitation_id BIGINT REFERENCES invitations(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    handled_at TIMESTAMPTZ
);
-- Une seule demande en attente par adresse : les envois répétés ne s'empilent pas.
CREATE UNIQUE INDEX access_requests_pending_idx ON access_requests (email) WHERE status = 'nouvelle';
CREATE INDEX access_requests_recent_idx ON access_requests (status, created_at DESC);
"""


MIGRATION_19_RATE_LIMITS = """
-- Freins anti-abus partagés par tous les processus du serveur (et qui survivent à un redémarrage).
-- Compteurs par tranche de temps ; la clé (adresse IP, e-mail) n'est gardée que sous forme d'empreinte.
CREATE TABLE rate_limits (
    scope TEXT NOT NULL,           -- connexion, inscription, echecs_connexion…
    key_hash TEXT NOT NULL,        -- sha256 de la clé
    bucket BIGINT NOT NULL,        -- numéro de la tranche de temps
    hits INT NOT NULL DEFAULT 1,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (scope, key_hash, bucket)
);
CREATE INDEX rate_limits_expires_idx ON rate_limits (expires_at);
"""


MIGRATION_20_TWO_FACTOR = """
-- Double authentification : secret chiffré (PLICO_SECRET_KEY), actif une fois confirmé par un premier
-- code ; dernière tranche de 30 s utilisée (un code ne sert qu'une fois) ; codes de secours hachés.
ALTER TABLE users ADD COLUMN totp_secret_encrypted TEXT;
ALTER TABLE users ADD COLUMN totp_enabled_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN totp_last_step BIGINT;
CREATE TABLE recovery_codes (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    used_at TIMESTAMPTZ
);
CREATE INDEX recovery_codes_user_idx ON recovery_codes (user_id);
"""

SCHEMA_VERSION = 20  # dernière migration : à tenir à jour avec la liste ci-dessous


def init_schema(connection: psycopg.Connection, dimension: int) -> list[int]:
    """Applique les migrations manquantes ; renvoie les numéros appliqués."""
    migrations = [
        (1, _migration_1(dimension)),
        (2, MIGRATION_2_PROJECTS),
        (3, MIGRATION_3_CONVERSATIONS),
        (4, MIGRATION_4_FICHES),
        (5, MIGRATION_5_MARKET_TYPE),
        (6, MIGRATION_6_INDEX_AND_READING),
        (7, MIGRATION_7_ACTIONS),
        (8, MIGRATION_8_DOCUMENTS_AND_DECISIONS),
        (9, MIGRATION_9_ACCOUNTS),
        (10, MIGRATION_10_JOBS_KEYS_REMINDERS),
        (11, MIGRATION_11_PASSWORD_RESET),
        (12, _migration_12(dimension)),
        (13, MIGRATION_13_WATCH_DIGEST_AND_PROJECTS),
        (14, MIGRATION_14_BID_DOSSIER),
        (15, MIGRATION_15_SEVERAL_DOCUMENTS_PER_PIECE),
        (16, MIGRATION_16_EMAIL_ALERTS),
        (17, MIGRATION_17_ACCOUNT_SECURITY),
        (18, MIGRATION_18_ACCESS_REQUESTS),
        (19, MIGRATION_19_RATE_LIMITS),
        (20, MIGRATION_20_TWO_FACTOR),
    ]
    assert migrations[-1][0] == SCHEMA_VERSION
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    done = {row[0] for row in connection.execute("SELECT version FROM schema_migrations")}
    applied = []
    for version, sql in migrations:
        if version in done:
            continue
        with connection.transaction():  # une migration passe entièrement ou pas du tout
            connection.execute(sql)
            connection.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
        applied.append(version)
    connection.commit()
    return applied


# --- Projets ---------------------------------------------------------------------

_PROJECT_SELECT = """
SELECT p.*, count(d.id) AS document_count, coalesce(sum(d.page_count), 0) AS page_count,
       -- Suivi : prochaine échéance non faite, tâches restantes, propositions à examiner.
       (SELECT min(t.due_at) FROM tasks t
        WHERE t.project_id = p.id AND NOT t.done AND t.due_at IS NOT NULL) AS next_due,
       (SELECT count(*) FROM tasks t WHERE t.project_id = p.id AND NOT t.done) AS open_tasks,
       (SELECT count(*) FROM proposals r
        WHERE r.project_id = p.id AND r.status = 'en_attente') AS pending_proposals
FROM projects p LEFT JOIN documents d ON d.project_id = p.id
"""


def list_projects(connection: psycopg.Connection, owner_id: int | None = None) -> list[dict]:
    """Les projets d'un compte ; sans compte (ligne de commande, sur le serveur) : tous."""
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            _PROJECT_SELECT + " WHERE %(owner)s::bigint IS NULL OR p.owner_id = %(owner)s"
            " GROUP BY p.id ORDER BY p.updated_at DESC", {"owner": owner_id}
        ).fetchall()


def get_project(connection: psycopg.Connection, project_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            _PROJECT_SELECT + " WHERE p.id = %s GROUP BY p.id", (project_id,)
        ).fetchone()


def create_project(connection: psycopg.Connection, **fields) -> dict:
    fields = {k: v for k, v in fields.items() if k in CREATE_FIELDS and v is not None}
    fields.setdefault("role", "soumissionnaire")
    fields.setdefault("status", STATUSES[fields["role"]][0])
    columns = ", ".join(fields)
    placeholders = ", ".join(["%s"] * len(fields))
    project_id = connection.execute(
        f"INSERT INTO projects ({columns}) VALUES ({placeholders}) RETURNING id",
        list(fields.values()),
    ).fetchone()[0]
    connection.commit()
    return get_project(connection, project_id)


def update_project(connection: psycopg.Connection, project_id: int, **fields) -> dict | None:
    fields = {key: value for key, value in fields.items() if key in PROJECT_FIELDS}
    if fields:
        assignments = ", ".join(f"{key} = %s" for key in fields)
        connection.execute(
            f"UPDATE projects SET {assignments}, updated_at = now() WHERE id = %s",
            [*fields.values(), project_id],
        )
        connection.commit()
    return get_project(connection, project_id)


def delete_project(connection: psycopg.Connection, project_id: int) -> bool:
    """Supprime le projet, ses documents et leurs morceaux (ON DELETE CASCADE)."""
    deleted = connection.execute("DELETE FROM projects WHERE id = %s", (project_id,)).rowcount
    connection.commit()
    return deleted > 0


def touch_project(connection: psycopg.Connection, project_id: int) -> None:
    """Remonte le projet en tête de liste quand on y ajoute un document."""
    connection.execute("UPDATE projects SET updated_at = now() WHERE id = %s", (project_id,))
    connection.commit()


# --- Documents -------------------------------------------------------------------


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def store_document(
    connection: psycopg.Connection,
    project_id: int,
    filename: str,
    sha256: str,
    page_count: int,
    chunks: list[Chunk],
    embeddings: list[list[float]],
) -> int:
    """Enregistre un document dans un projet ; s'il y est déjà, ses morceaux sont remplacés."""
    if len(chunks) != len(embeddings):
        raise ValueError("Il faut exactement un embedding par morceau")
    with connection.transaction():
        document_id = connection.execute(
            """
            INSERT INTO documents (project_id, filename, sha256, page_count)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (project_id, sha256) DO UPDATE
                SET filename = EXCLUDED.filename, page_count = EXCLUDED.page_count
            RETURNING id
            """,
            (project_id, filename, sha256, page_count),
        ).fetchone()[0]
        connection.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO chunks (document_id, page, section, chunk_index, content, embedding)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [
                    (document_id, c.page, c.section, c.index, c.content, Vector(e))
                    for c, e in zip(chunks, embeddings)
                ],
            )
    return document_id


def list_documents(connection: psycopg.Connection, project_id: int) -> list[dict]:
    rows = connection.execute(
        """
        SELECT d.id, d.filename, d.page_count, count(c.id), d.created_at
        FROM documents d LEFT JOIN chunks c ON c.document_id = d.id
        WHERE d.project_id = %s
        GROUP BY d.id ORDER BY d.created_at DESC
        """,
        (project_id,),
    ).fetchall()
    return [
        {"id": r[0], "filename": r[1], "pages": r[2], "chunks": r[3], "created_at": r[4]}
        for r in rows
    ]


def get_document(connection: psycopg.Connection, document_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT id, project_id, filename, page_count FROM documents WHERE id = %s",
            (document_id,),
        ).fetchone()


def delete_document(connection: psycopg.Connection, document_id: int) -> bool:
    """Supprime un document et ses morceaux (ON DELETE CASCADE)."""
    deleted = connection.execute(
        "DELETE FROM documents WHERE id = %s", (document_id,)
    ).rowcount
    connection.commit()
    return deleted > 0


# --- Conversations ---------------------------------------------------------------
# Une conversation appartient à un projet ; elle garde les questions et les réponses
# pour que les questions suivantes puissent s'y référer (« et pour le lot 2 ? »).

CONVERSATION_TITLE_CHARS = 80


def list_conversations(connection: psycopg.Connection, project_id: int) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   count(m.id) FILTER (WHERE m.role = 'user') AS question_count
            FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id
            WHERE c.project_id = %s
            GROUP BY c.id ORDER BY c.updated_at DESC
            """,
            (project_id,),
        ).fetchall()


def get_conversation(connection: psycopg.Connection, conversation_id: int) -> dict | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT id, project_id, title, created_at, updated_at FROM conversations WHERE id = %s",
            (conversation_id,),
        ).fetchone()


def list_messages(connection: psycopg.Connection, conversation_id: int) -> list[dict]:
    with connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT id, role, content, payload, created_at FROM messages "
            "WHERE conversation_id = %s ORDER BY id",
            (conversation_id,),
        ).fetchall()


def save_exchange(
    connection: psycopg.Connection,
    project_id: int,
    conversation_id: int | None,
    question: str,
    answer: str,
    payload: dict,
) -> int:
    """Enregistre une question et sa réponse ; crée la conversation si besoin.

    Appelée seulement après une réponse réussie : un échec ne laisse ni conversation
    vide ni question sans réponse.
    """
    with connection.transaction():
        if conversation_id is None:
            title = question if len(question) <= CONVERSATION_TITLE_CHARS else (
                question[: CONVERSATION_TITLE_CHARS - 1].rstrip() + "…"
            )
            conversation_id = connection.execute(
                "INSERT INTO conversations (project_id, title) VALUES (%s, %s) RETURNING id",
                (project_id, title),
            ).fetchone()[0]
        else:
            connection.execute(
                "UPDATE conversations SET updated_at = now() WHERE id = %s", (conversation_id,)
            )
        connection.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (%s, 'user', %s)",
            (conversation_id, question),
        )
        connection.execute(
            "INSERT INTO messages (conversation_id, role, content, payload) "
            "VALUES (%s, 'assistant', %s, %s)",
            (conversation_id, answer, Jsonb(payload)),
        )
    return conversation_id


def delete_conversation(connection: psycopg.Connection, conversation_id: int) -> bool:
    deleted = connection.execute(
        "DELETE FROM conversations WHERE id = %s", (conversation_id,)
    ).rowcount
    connection.commit()
    return deleted > 0


# --- Fiches de synthèse ------------------------------------------------------------

def save_fiche(connection: psycopg.Connection, project_id: int, fiche: dict) -> dict:
    """Enregistre la fiche (remplace la précédente) avec la liste des documents utilisés."""
    document_ids = [d["id"] for d in list_documents(connection, project_id)]
    connection.execute(
        """
        INSERT INTO fiches (project_id, fields, sources, document_ids, method, passages_read)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (project_id) DO UPDATE SET fields = EXCLUDED.fields,
            sources = EXCLUDED.sources, document_ids = EXCLUDED.document_ids,
            method = EXCLUDED.method, passages_read = EXCLUDED.passages_read, generated_at = now()
        """,
        (project_id, Jsonb(fiche["fields"]), Jsonb(fiche["sources"]), document_ids,
         fiche["method"], fiche["passages_read"]),
    )
    connection.commit()
    return get_fiche(connection, project_id)


def get_fiche(connection: psycopg.Connection, project_id: int) -> dict | None:
    """La fiche, et `stale` = des documents ont changé depuis sa génération."""
    with connection.cursor(row_factory=dict_row) as cursor:
        fiche = cursor.execute(
            "SELECT fields, sources, document_ids, method, passages_read, generated_at "
            "FROM fiches WHERE project_id = %s",
            (project_id,),
        ).fetchone()
    if fiche is not None:
        current = sorted(d["id"] for d in list_documents(connection, project_id))
        fiche["stale"] = sorted(fiche["document_ids"]) != current
    return fiche


# --- Modèle d'embeddings de l'index ---------------------------------------------------

class IndexMismatch(AppError):
    status = 409


def check_index(connection: psycopg.Connection, embedder_name: str, dimension: int) -> None:
    """Refuse d'utiliser un autre modèle d'embeddings que celui qui a indexé la base.

    Première utilisation : on enregistre le modèle courant (une base déjà indexée l'a été
    avec le modèle configuré jusqu'ici).
    """
    row = connection.execute("SELECT embedding_model, dimension FROM index_info").fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO index_info (embedding_model, dimension) VALUES (%s, %s)",
            (embedder_name, dimension),
        )
        connection.commit()
        return
    if tuple(row) != (embedder_name, dimension):
        raise IndexMismatch(
            f"Les documents ont été indexés avec « {row[0]} » ({row[1]} dimensions), mais le modèle "
            f"d'embeddings configuré est « {embedder_name} » ({dimension}). Lance "
            "« python -m plico reindex » pour refaire l'index, ou remets l'ancien modèle dans .env."
        )


def all_chunks_for_reindex(connection: psycopg.Connection) -> list[tuple]:
    return connection.execute(
        "SELECT c.id, d.filename, c.section, c.content FROM chunks c "
        "JOIN documents d ON d.id = c.document_id ORDER BY c.id"
    ).fetchall()


def replace_embeddings(
    connection: psycopg.Connection,
    ids: list[int],
    vectors: list[list[float]],
    embedder_name: str,
    dimension: int,
) -> None:
    """Remplace tous les vecteurs d'un coup (transaction) ; change la dimension si besoin."""
    current = connection.execute(
        "SELECT atttypmod FROM pg_attribute WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'"
    ).fetchone()[0]
    with connection.transaction():
        if current != dimension:
            connection.execute("DROP INDEX IF EXISTS chunks_embedding_idx")
            connection.execute("ALTER TABLE chunks DROP COLUMN embedding")
            connection.execute(f"ALTER TABLE chunks ADD COLUMN embedding VECTOR({int(dimension)})")
        with connection.cursor() as cursor:
            cursor.executemany(
                "UPDATE chunks SET embedding = %s WHERE id = %s",
                [(Vector(v), i) for i, v in zip(ids, vectors)],
            )
        if current != dimension:
            connection.execute("ALTER TABLE chunks ALTER COLUMN embedding SET NOT NULL")
            connection.execute(
                "CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops)"
            )
        # Avis de la veille : leurs vecteurs viennent de l'ancien modèle ; la veille les recalculera.
        if connection.execute("SELECT to_regclass('notices')").fetchone()[0]:
            if current != dimension:
                connection.execute("ALTER TABLE notices DROP COLUMN embedding")
                connection.execute(f"ALTER TABLE notices ADD COLUMN embedding VECTOR({int(dimension)})")
            else:
                connection.execute("UPDATE notices SET embedding = NULL")
        connection.execute(
            "INSERT INTO index_info (id, embedding_model, dimension) VALUES (1, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET embedding_model = EXCLUDED.embedding_model, "
            "dimension = EXCLUDED.dimension",
            (embedder_name, dimension),
        )
