# Plico

**Vos appels d'offres, sourcés et suivis.** Plico analyse les dossiers d'appels d'offres, côté soumissionnaire comme côté acheteur. Chaque appel d'offres est un **projet** qui regroupe ses documents ; les réponses citent le document et la page d'origine, et leurs chiffres sont vérifiés.

## Déjà en place

- **Site public** : page d'accueil pour les visiteurs, écrite à la première personne par son fondateur (situations vécues « Vous connaissez ça ? », section « Qui est derrière Plico », ce que fait Plico, pour qui, prise en main en six étapes, tarifs : bêta gratuite avec ses quotas, clé d'IA personnelle sans quota, organisations sur demande ; questions fréquentes : obtenir Plico, rien à installer, fin de la bêta ; logo), formulaire « Demander un accès » ; l'administrateur répond depuis « Administration > Demandes d'accès », et « Inviter » envoie un lien d'inscription au code déjà rempli. Le site reste visible une fois connecté (« Se connecter » devient « Ouvrir l'application ») ; l'application est à `/app`. Les pages HTML sont servies en `Cache-Control: no-cache`, pour qu'une nouvelle version s'affiche sans vider le cache
- **Dossier de réponse** : « Mes pièces » (documents permanents avec leurs dates), rapprochement de chaque pièce exigée avec un ou plusieurs documents (suggéré par l'IA, confirmé par l'utilisateur), validité vérifiée à la date limite, « prêt à déposer », export ZIP avec bordereau, dépôt déclaré par l'utilisateur
- **Veille des appels d'offres** : chaque matin, collecte des avis en ligne (Banque mondiale pour le Maroc et l'Afrique francophone ; Quotidien des marchés publics du Burkina Faso, lu par le modèle et vérifié page par page ; alertes e-mail des portails, reçues sur une adresse propre à chaque compte ou collées), puis tri selon « Mon entreprise » : note sur 100, raisons et points bloquants ; e-mail du matin avec les meilleurs avis ; « Créer le projet » depuis un avis (avis importé, fiche lancée, premières tâches)
- **Prêt pour la production** : traitements longs (import, OCR, fiche) en arrière-plan par un worker, rappels d'échéances par e-mail, clé d'IA personnelle chiffrée (sans quota), image Docker, HTTPS automatique (Caddy ou Railway), fichiers sur le disque ou dans un stockage objet (Cloudflare R2), e-mails par SMTP ou par l'API de Brevo, sauvegardes quotidiennes
- **Comptes** : inscription sur invitation (bêta fermée) avec acceptation des conditions, connexion par e-mail et mot de passe ; chaque utilisateur ne voit que ses projets et leurs données ; quotas par jour ; mot de passe oublié (lien par e-mail) ; œil pour afficher ou masquer le mot de passe saisi ; appareils connectés (déconnecter l'un ou tous) ; export de toutes ses données (ZIP) ; suppression du compte et de toutes ses données ; pages « Conditions d'utilisation » et « Confidentialité » (éditeur : auto-entrepreneur au Maroc, droit marocain, loi 09-08)
- **Administration** : comptes et leur activité (jamais le contenu des projets), désactiver ou réactiver un compte, lien de nouveau mot de passe, invitations, journal de sécurité
- **Surveillance** : page « État du service » pour l'administrateur (signe de vie du worker, tâches en attente et en échec, taille et connexions de la base, sources de la veille, avec la liste des points à surveiller) ; requêtes lentes ou en erreur notées dans le journal ; suivi des erreurs par Sentry en option, sans aucune donnée personnelle
- **Protections** : limites par adresse IP (adresse lue de façon sûre derrière le proxy, impossible à falsifier), refus des requêtes venues d'autres sites, taille des requêtes bornée pendant leur lecture (même sans Content-Length), aucun script écrit dans les pages (politique de sécurité stricte : seuls les fichiers du site s'exécutent), HTTPS imposé (HSTS) et cookie Secure dès que le site est en https, contenu réel des fichiers vérifié, mots de passe trop faciles refusés, journal de sécurité, ménage automatique des données périmées. Audit complet du 2026-12-08 : voir « Sécurité » plus bas
- **Double authentification** : code à 6 chiffres d'une application d'authentification (Google Authenticator, Microsoft Authenticator, Aegis…) en plus du mot de passe ; obligatoire pour accéder à l'administration, facultative pour les autres comptes ; 8 codes de secours à usage unique
- Projets : un par appel d'offres, avec rôle (soumissionnaire ou acheteur), statut, référence, maître d'ouvrage, date limite ; recherche et questions limitées au projet ouvert
- Lecture des PDF page par page, avec OCR français pour les pages scannées
- Découpage qui conserve la page et l'article
- Indépendant du fournisseur d'IA : Gemini, Anthropic (Claude), OpenAI, xAI (Grok), Mistral, DeepSeek, Groq, OpenRouter, Ollama en local ou toute API compatible OpenAI, réglés dans `.env` (génération et embeddings séparément)
- Embeddings stockés dans PostgreSQL/pgvector
- Recherche hybride : vecteurs + plein texte français, fusionnés par Reciprocal Rank Fusion
- Vérification automatique des chiffres et dates de chaque réponse dans la source citée
- Interface web : **tableau de bord** (projets en cours, échéances sous 7 jours et dates dépassées, propositions à valider, meilleurs avis de la veille), barre latérale avec icônes, projets clos rangés à part, pied de page sur chaque écran (conditions, confidentialité, contact, site), création et suivi, documents par projet, questions, sources cliquables. Toute l'application vouvoie l'utilisateur, comme le site public, et l'IA a pour consigne de le vouvoyer aussi
- Réponse rédigée par le modèle à partir des seuls passages retrouvés, avec citations [n] vers fichier et page
- Marchés publics et privés : appels d'offres, consultations, demandes de prix ou de devis ; le type de marché est choisi ou détecté dans les documents
- Fiche de synthèse automatique : date limite, montants, lots ou prestations, pièces à fournir, critères, conditions de paiement, garanties, contact, points d'attention ; chaque champ cité et vérifié, et la date limite, la référence et le maître d'ouvrage complètent le projet
- **Agent** : le modèle mène lui-même sa recherche avec des outils (rechercher, lire une page, consulter la fiche, calculer, compter des jours), plusieurs fois si besoin, et chaque étape s'affiche en direct ; la réponse reste citée et vérifiée, et les calculs sont des sources citables
- **Actions avec validation humaine** : l'agent propose la checklist des pièces à fournir et l'échéancier (dépôt, visite, questions…), chaque élément sourcé et ses dates vérifiées ; rien n'est ajouté avant ton clic. Onglet Suivi (cocher, ajouter, supprimer) et rappels des échéances sur le tableau de bord
- **Rédaction de documents** : demande d'éclaircissements, courrier d'accompagnement, trame de mémoire technique ; côté acheteur, réponse aux candidats, avis rectificatif, demande de compléments, lettres de notification et aux candidats non retenus ; autre courrier sur l'objet de ton choix ; brouillon cité et vérifié, relu et corrigé avant d'être enregistré, export Word
- **Aide au go / no-go** : grille critère par critère (exigence citée, appréciation, commentaire) comparée au profil de l'entreprise ; l'agent recommande, l'utilisateur décide (un no-go passe le projet en « Abandonné »)
- **Mon entreprise** : nom, signataire et présentation, que l'agent utilise sans jamais rien inventer d'autre
- Conversations : les questions s'enchaînent comme avec un chatbot (« et pour le lot 2 ? »), chaque conversation est enregistrée dans son projet
- Gestion des erreurs : messages clairs en français (fichier invalide, IA indisponible, base arrêtée…), sans jamais exposer de détail interne

## Feuille de route

| Étape | Contenu | État |
| --- | --- | --- |
| 1. Projets | Un appel d'offres = un projet, documents et questions cloisonnés | Fait |
| 2. Fiche de synthèse | Extraction structurée (objet, lots, cautions, date limite, pièces, critères), chaque champ cité et vérifié | Fait |
| 3. Agent | Boucle agentique avec appel d'outils, indépendante du fournisseur, étapes visibles | Fait |
| 4a. Actions | Validation humaine des propositions de l'agent ; checklist, échéancier et rappels | Fait |
| 4b. Actions | Rédaction de documents (export Word), aide au go / no-go, profil de l'entreprise | Fait |
| 5a. Comptes | Invitations, connexion, cloisonnement par compte, quotas, suppression du compte | Fait |
| 5b. Production | Image Docker, HTTPS, traitements en arrière-plan, rappels par e-mail, sauvegardes, clé d'IA personnelle | Fait |
| 5c. Mise en ligne | Railway (application, worker, sauvegarde planifiée), fichiers dans Cloudflare R2, e-mails par Brevo | Application et worker en ligne sur Railway, fichiers dans R2, e-mails par Brevo, sauvegarde de la base chaque nuit dans R2 (restauration vérifiée) |
| 6a. Veille : collecte et tri | Avis en ligne (Banque mondiale, Quotidien du Burkina), tri par compte, page Veille | Fait |
| 6b. Veille : récapitulatif | E-mail du matin, « Créer le projet » depuis un avis | Fait |
| 6c. Dossier de réponse | Pièces permanentes, assemblage, « prêt à déposer » (dépôt par l'utilisateur) | Fait |
| 7. Plateforme | Administration, sessions, export des données, pages légales, protections contre les attaques, interface harmonisée | Fait |

## Installation

Prérequis : Python 3.11+ et Docker. Facultatif : Tesseract avec la langue française, pour lire les pages scannées (sans lui, ces pages sont signalées et ignorées).

```bash
python -m venv .venv
source .venv/bin/activate        # Windows : .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # puis choisis le fournisseur d’IA et mets sa clé dans .env
docker compose up -d             # port 5433 déjà pris ? PLICO_DB_PORT=5435 docker compose up -d, et DATABASE_URL en conséquence
export PYTHONPATH=src            # Windows PowerShell : $env:PYTHONPATH="src"
python -m plico init-db
python -m plico create-admin ton@email   # le premier compte (reprend les projets existants)
```

## Développement local

`python -m plico serve` lance aussi le worker (import, fiche, rappels) : une seule commande suffit en développement. Les e-mails sont écrits dans le journal du serveur tant qu'aucun service d'e-mails n'est configuré (`BREVO_API_KEY` ou `SMTP_HOST`).

> ⚠ Identifiants **de développement uniquement**, pour la base locale. Ne jamais les réutiliser en ligne : sur un serveur, crée l'administrateur avec `create-admin` et un vrai mot de passe, et change le mot de passe de PostgreSQL.

| Élément | Valeur |
| --- | --- |
| Page d'accueil | http://127.0.0.1:8000 |
| Application | http://127.0.0.1:8000/app |
| Compte administrateur | `admin@plico.test` / `plico-dev-2026` |
| Base PostgreSQL | `postgresql://ao:ao@localhost:5433/ao` (utilisateur `ao`, mot de passe `ao`) |

Si le port 5433 est déjà pris (par la base d'un autre projet), lance la base sur un autre port, et règle `DATABASE_URL` en conséquence (PowerShell) :

```powershell
$env:PLICO_DB_PORT="5435"; docker compose up -d
$env:DATABASE_URL="postgresql://ao:ao@localhost:5435/ao"; $env:PYTHONPATH="src"
.venv\Scripts\python -m plico init-db
.venv\Scripts\python -m plico serve
```

Mot de passe oublié en local : sans service d'e-mails, le lien apparaît dans le journal du serveur (la console de `plico serve`).

Pour recréer le compte administrateur sur une base neuve : `python -m plico create-admin admin@plico.test`, puis taper `plico-dev-2026` deux fois.

Tests sur base réelle, avec une base jetable qui ne touche pas à tes données :

```bash
docker run -d --rm --name plico-test-db -e POSTGRES_USER=ao -e POSTGRES_PASSWORD=ao -e POSTGRES_DB=ao_test -p 5434:5432 pgvector/pgvector:pg16
TEST_DATABASE_URL=postgresql://ao:ao@localhost:5434/ao_test pytest
docker stop plico-test-db
```

## Utilisation

### Interface web

Connecte-toi avec le compte administrateur. Pour inviter quelqu'un : « Invitations » en bas de la barre latérale (ou `python -m plico invite --note "Cabinet X"`), puis envoie-lui le code ; il s'inscrit avec « Créer un compte ». « Mon compte » montre la consommation du jour, permet de changer de mot de passe et de supprimer le compte.

```bash
python -m plico serve
```

Ouvre http://127.0.0.1:8000 : crée un projet, glisse les PDF du dossier dans l'onglet Documents (50 Mo maximum par fichier). La **fiche de synthèse** se génère alors toute seule (onglet Fiche, ouvert par défaut) et se met à jour à chaque ajout de documents ; un clic sur une pastille montre le passage source. Les champs vides du projet (type de marché, date limite, référence, maître d'ouvrage ou client) sont remplis depuis la fiche ; s'ils sont déjà remplis avec une autre valeur, la fiche propose de les remplacer. Ensuite, pose tes questions dans l'onglet Questions. Trois modes : **Agent** (par défaut) mène plusieurs recherches si besoin, lit des pages entières, consulte la fiche et fait les calculs, en affichant chaque étape pendant qu'il travaille (puis repliées dans « Démarche de l'agent ») ; **Réponse rapide** fait une seule recherche puis répond ; **Passages seuls** affiche la recherche brute, sans IA. Tu peux enchaîner les questions : l'assistant garde le fil, affiche la question telle qu'il l'a comprise, et les conversations précédentes restent accessibles dans la liste en haut. Les pastilles [n] renvoient vers le passage cité, et « Ouvrir à la page » ouvre le PDF à la bonne page. L'en-tête du projet reste fixe ; seule la conversation défile. Les sources de chaque réponse sont repliées (« Sources : … ») et le ✓ indique que tous les chiffres et dates ont été retrouvés dans la source citée. La suppression d'un projet se fait depuis « Modifier ».

L'onglet **Suivi** regroupe l'échéancier, les pièces à fournir et les autres tâches du projet. Le bouton « Préparer avec l'agent » lui demande de lire le dossier et de *proposer* la checklist et l'échéancier ; la proposition s'affiche avec, pour chaque élément, sa page source et la vérification de sa date (✓ vérifiée, ⚠ à vérifier, ? sans source). Décoche ce que tu ne veux pas, puis « Ajouter au suivi » ou « Refuser ». Tu peux aussi le demander dans une question (« ajoute les pièces administratives au suivi »), et ajouter, cocher ou supprimer des éléments à la main. Les échéances des 30 prochains jours (et celles en retard) s'affichent sur le tableau de bord, et la plus proche dans la liste des projets.

Depuis l'onglet Suivi, « Demander à l'agent » propose aussi de **rédiger un document** (demande d'éclaircissements, courrier d'accompagnement, trame de mémoire technique ; réponse aux candidats côté acheteur) et, côté soumissionnaire, une **aide au go / no-go**. Le brouillon s'affiche dans un éditeur : corrige-le, puis « Enregistrer le document » ; il rejoint la liste « Documents rédigés », où il reste modifiable et se télécharge en Word (sans les citations [n], les « [à compléter : …] » surlignés). La grille go / no-go montre chaque critère avec l'exigence citée et son appréciation, et l'avis de l'agent ; c'est toi qui cliques « Go » ou « No-go ». Renseigne d'abord **Mon entreprise** (barre latérale) : nom, signataire, chiffre d'affaires, références… L'agent ne sait de ton entreprise que ce qui y est écrit.

Sur téléphone, les projets s'ouvrent avec le bouton ☰, et les options de question avec ⚙. Pour essayer depuis un téléphone sur le même Wi-Fi : `python -m plico serve --host 0.0.0.0`, puis ouvre `http://<adresse-IP-du-PC>:8000`. Le serveur de développement n'a pas de HTTPS : n'utilise cette option que sur un réseau de confiance.

### Ligne de commande

```bash
python -m plico project-create "Maintenance informatique" --reference "AO 12/2026" --market public
python -m plico projects                                   # liste, avec les identifiants
python -m plico ingest chemin/vers/pdfs --project 1
python -m plico search "Quel est le montant de la caution provisoire ?" --project 1
python -m plico ask "Quel est le montant de la caution provisoire ?" --project 1
python -m plico agent "Total des cautions des 3 lots ?" --project 1   # l'agent, étapes affichées
python -m plico chat --project 1                           # conversation dans le terminal (--agent : avec l'agent)
python -m plico fiche --project 1                          # fiche de synthèse
python -m plico reindex                                    # après un changement de modèle d'embeddings
```

`ask` affiche la réponse, les sources citées et la vérification des chiffres. Options : `-k` (nombre de passages envoyés au modèle, 8 par défaut), `--project` et `--document-id` pour limiter la recherche.

### Mise à jour de la base

`python -m plico init-db` applique les migrations qui manquent (table `schema_migrations`) ; à relancer après chaque mise à jour du code. Les documents indexés avant l'arrivée des projets sont rangés dans un projet « Documents importés ».

## Tests

```bash
pytest
```

Les tests sur base réelle (recherche, réponse, interface web) s'exécutent si `TEST_DATABASE_URL` est défini, par exemple :

```bash
docker compose exec db psql -U ao -c "CREATE DATABASE ao_test"
TEST_DATABASE_URL=postgresql://ao:ao@localhost:5433/ao_test pytest
```

Ces tests n'appellent aucun service d'IA : ils utilisent de faux modèles locaux (et un faux serveur pour l'adaptateur compatible OpenAI). Ils vident les tables de cette base : utilise une base dédiée aux tests. Le test d'OCR est ignoré si Tesseract n'est pas installé.

Le plus rapide : une base jetable, gardée en mémoire (rien n'est écrit sur le disque) :

```bash
docker run -d --rm --name plico-test-db --tmpfs /var/lib/postgresql/data -p 5434:5432 \
  -e POSTGRES_USER=ao -e POSTGRES_PASSWORD=ao -e POSTGRES_DB=ao_test pgvector/pgvector:pg16 -c fsync=off
TEST_DATABASE_URL=postgresql://ao:ao@localhost:5434/ao_test pytest
```

### Intégration continue (GitHub Actions)

À chaque envoi sur `main` et à chaque demande de fusion, `.github/workflows/ci.yml` lance sur GitHub :

- tous les tests, sur une base PostgreSQL + pgvector neuve et avec l'OCR français installé ;
- `pip-audit` : les dépendances Python comparées aux failles connues (aussi chaque lundi, car une faille peut être publiée sans que le code change) ;
- la syntaxe des scripts de l'interface (`node --check`) ;
- l'absence de tiret long dans le projet.

Le résultat s'affiche à côté de chaque commit (coche verte ou croix rouge) : on ne déploie pas sur une croix rouge. `.github/dependabot.yml` propose chaque semaine les mises à jour des dépendances Python (les petites regroupées), chaque mois celles des actions GitHub et de l'image Docker ; les vérifications tournent sur chacune avant de la fusionner.

## Taille des documents

Mesures avec Gemini (offre gratuite), sur des dossiers fictifs dont les informations clés sont dispersées :

| Dossier | Questions | Fiche de synthèse |
| --- | --- | --- |
| 50 pages (189 morceaux) | information retrouvée page 49, en 1 à 3 s | toutes les informations clés retrouvées et vérifiées |
| 200 pages (607 morceaux) | - | **lecture intégrale en 13 s** : les 7 informations clés retrouvées à la bonne page (1, 63, 118, 152, 177, 191, 199), toutes vérifiées |

La fiche lit **tout le dossier** tant qu'il tient dans la fenêtre du modèle (environ 1 000 pages pour une fenêtre d'un million de jetons) ; au-delà, elle revient aux passages les plus pertinents et le signale. L'import est freiné par le quota gratuit des embeddings (100 morceaux par minute : environ une minute pour 50 pages). Limite : 50 Mo par fichier.

## Gestion des erreurs

Toutes les erreurs passent par `plico/errors.py`, qui les traduit en un message clair, le même dans l'interface et en ligne de commande :

| Situation | Code HTTP | Ce que voit l'utilisateur |
| --- | --- | --- |
| Fichier vide, corrompu, protégé par mot de passe, > 50 Mo | 422 / 413 | La cause et quoi faire |
| PDF scanné sans Tesseract | 200 ou 422 | Les pages lisibles sont indexées, les pages scannées signalées |
| Saisie invalide | 422 | Message en français par champ |
| Quota du fournisseur d'IA, panne, pas d'internet | 503 | Réessayer plus tard (quota du jour : le dire) |
| Clé API refusée | 502 | Vérifier la clé dans `.env` |
| Modèle d'embeddings différent de celui de l'index | 409 | Lancer `python -m plico reindex` |
| Base de données arrêtée (abandon après 5 s) | 503 | `docker compose up -d` |
| Bug | 500 | Message générique avec une référence ; la trace complète est dans le journal du serveur |

Les appels au fournisseur d'IA sont relancés automatiquement sur les erreurs temporaires. Quand le fournisseur indique combien attendre (quota par minute), Plico respecte ce délai, jusqu'à 90 s ; au-delà, c'est le quota de la journée qui est épuisé, et attendre ne servirait à rien. Les embeddings sont calculés avant toute écriture : un envoi qui échoue ne laisse rien à moitié enregistré.

## Fournisseurs d'IA

Plico ne dépend d'aucun fournisseur : tout se règle dans `.env` (voir `.env.example`).

- **Génération** (réponses, fiche) : `LLM_PROVIDER`, `LLM_MODEL`, `LLM_FALLBACK_MODEL`. Fournisseurs prévus : `gemini`, `anthropic` (Claude), `openai`, `xai`, `mistral`, `deepseek`, `groq`, `openrouter`, `ollama` (local, sans clé), ou `compatible` avec `LLM_BASE_URL` pour toute autre API compatible OpenAI. La clé est lue dans `LLM_API_KEY`, sinon dans celle du fournisseur (`XAI_API_KEY`…). Changer de modèle de génération ne demande rien d'autre.
- **Embeddings** (recherche) : `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_DIM`, réglés à part (certains fournisseurs n’en proposent pas, comme Anthropic ; on garde alors Gemini, OpenAI, Mistral ou Ollama pour la recherche). La base retient le modèle qui l'a indexée : avec un autre modèle, Plico refuse de chercher (les vecteurs ne seraient pas comparables) et demande `python -m plico reindex`, qui recalcule tout l'index, change sa dimension si besoin, et ne touche à rien si le fournisseur échoue en route.
- Les anciens réglages (`GEMINI_API_KEY`, `GENERATION_MODEL`, `GENERATION_FALLBACK_MODEL`) restent reconnus.

Architecture : `plico/providers/` contient un adaptateur par famille (`gemini.py`, `claude.py` pour Anthropic avec son SDK officiel, `openai_compat.py` pour toutes les API compatibles OpenAI) ; chacun traduit les erreurs de son fournisseur en erreurs communes (`base.py` : temporaire, quota avec délai, clé refusée, requête refusée). Le reste du code (relances, repli sur le modèle de secours dans `chain.py`, messages d'erreur) ne connaît que ces erreurs communes. Ajouter un fournisseur au protocole différent = écrire un adaptateur, sans toucher au reste.

## L'agent

Jusqu'à l'étape 2, c'est le code qui décide du déroulé : une recherche, puis une réponse. Avec l'agent, c'est le **modèle** qui décide, à chaque tour, s'il a besoin d'un outil ou s'il peut répondre (boucle agentique, `plico/agent.py`) :

```
tant que le modèle demande des outils (6 tours au plus) :
    exécuter chaque outil demandé (5 au plus par tour), lui renvoyer tous les résultats
sa dernière réponse, sans appel d'outil, est la réponse finale
```

| Outil | Rôle |
| --- | --- |
| `rechercher` | Recherche hybride dans le projet, éventuellement dans un seul document |
| `lire_page` | Une page entière : passage coupé, tableau, article cité ailleurs |
| `consulter_fiche` | La fiche de synthèse déjà extraite, avec ses passages sources |
| `calculer` | Arithmétique exacte (totaux, pourcentages) : le modèle ne calcule pas de tête |
| `compter_jours` | Jours calendaires et ouvrés entre deux dates (« combien de jours avant la date limite ? ») |
| `consulter_suivi` | Pièces, échéances et tâches déjà suivies, propositions en attente |
| `proposer_taches` | Propose des éléments à ajouter au suivi : rien n'est ajouté avant validation |
| `proposer_document` | Propose un brouillon de document : rien n'est enregistré avant relecture |
| `proposer_go_no_go` | Propose une grille d'aide à la décision (soumissionnaire seulement) : l'utilisateur décide |

Ce qui reste entre les mains du code, jamais du modèle :
- **Le périmètre** : les outils ne voient que le projet ouvert ; le modèle ne choisit pas le projet, et le filtre de document de l'interface s'impose à lui.
- **Aucune modification directe** : le seul outil qui écrit (`proposer_taches`) crée une proposition, que l'utilisateur valide ou refuse (voir ci-dessous).
- **Des limites** : 8 tours et 5 outils par tour au plus ; avant le dernier tour, le modèle est prié de conclure, et si ce dernier tour a encore servi à un outil (une proposition, par exemple), un tour de clôture sans outil lui permet d'en rendre compte.
- **Les citations** : chaque passage lu reçoit un numéro unique pour toute la réponse (un passage relu garde le sien). Les [n] et la vérification des chiffres fonctionnent donc comme pour une réponse simple. Un résultat de `calculer` ou `compter_jours` devient lui aussi une source (« Calcul de Plico ») : un total qui n'est écrit dans aucun document est quand même sourcé et vérifié.
- **Les erreurs d'outil** (outil inconnu, arguments invalides, document ou page introuvable) sont renvoyées au modèle, qui peut se corriger au tour suivant, au lieu d'interrompre la réponse.
- **Le texte des documents reste une donnée** : les consignes demandent d'ignorer toute instruction qu'il contiendrait.

**Indépendant du fournisseur** : chaque fournisseur a son format d'appel d'outils (Gemini : `function_call` / `function_response` ; Anthropic : blocs `tool_use` / `tool_result` ; API compatibles OpenAI : `tool_calls` et messages `tool`). L'agent ne connaît qu'un format commun (`plico/providers/base.py` : `Tool`, `ToolCall`, `ToolResult`, `AssistantTurn`…), que chaque adaptateur traduit dans les deux sens. Certains modèles signent leur raisonnement et exigent qu'on le leur renvoie (blocs `thinking` d'Anthropic, `thought_signature` de Gemini 3, `reasoning_content` de DeepSeek) : la réponse brute est conservée et renvoyée telle quelle **au même modèle** ; si la chaîne bascule sur le modèle de secours en pleine boucle, il reçoit la version commune.

**Étapes visibles** : la route `POST /api/projects/{id}/agent` répond en flux (NDJSON, une ligne JSON par événement : `step` au début et à la fin de chaque outil, `note` quand le modèle commente, puis `answer` ou `error`). L'interface affiche chaque étape au moment où elle se produit, au lieu d'une attente muette. Une erreur survenue pendant le flux arrive comme un événement `error`, avec le même message clair qu'ailleurs, et rien n'est enregistré.

**Conversation** : l'agent reçoit les 3 derniers échanges (sans leurs anciens numéros de citation) et formule lui-même ses recherches : pas besoin de l'étape de reformulation de la réponse rapide.

## Actions et validation humaine

Une IA peut se tromper : une pièce oubliée, une date mal lue, un doublon. Pour tout ce qui **modifie** le projet, Plico sépare donc trois rôles (`plico/actions.py`) :

1. **L'agent propose** : son outil `proposer_taches` n'écrit qu'une proposition (table `proposals`). Chaque élément est contrôlé par le code (type, intitulé, format de date, numéros de sources), puis sa date et ses chiffres sont recherchés dans le passage cité, comme pour une réponse.
2. **L'utilisateur décide** : il voit la proposition, décoche ce qu'il ne veut pas, valide ou refuse.
3. **Plico applique** : seule la route de validation, appelée par ce clic, crée des tâches (table `tasks`). Elle verrouille la proposition le temps de l'appliquer (`SELECT … FOR UPDATE`) : un double clic ne crée rien en double, et une proposition déjà traitée est refusée (409). Un élément déjà présent dans le suivi n'est pas dupliqué.

La séparation est dans le code, pas seulement dans les consignes : l'agent n'a **aucun outil** capable d'écrire dans le suivi. Les consignes lui demandent en plus de ne proposer que si on le lui demande, de consulter d'abord le suivi (`consulter_suivi`) pour éviter les doublons, de tout regrouper en une proposition (une seule par question) et de dire qu'elle attend la validation, jamais que c'est fait.

La proposition est enregistrée dès que l'agent la fait, puis rattachée à la conversation : elle reste visible sous la réponse et dans l'onglet Suivi, avec son statut à jour (en attente, validée, refusée).

**Documents** : le brouillon est vérifié comme une réponse (chaque chiffre et date recherché dans le passage cité ; la numérotation des questions est ignorée, et une phrase sans citation n'est pas une erreur dans un courrier). L'agent cite [n] ce qu'il tire du dossier et écrit « [à compléter : …] » pour ce que ni le dossier ni le profil ne disent, au lieu d'inventer un nom, une référence ou une adresse. C'est la version relue par l'utilisateur qui est enregistrée (`drafts`) ; l'export Word (`plico/export.py`, python-docx) retire les citations et surligne les champs à compléter.

**Go / no-go** : chaque critère cite l'exigence du dossier (vérifiée dans la source) ; l'appréciation compare au profil « Mon entreprise » et, faute d'information, reste « à vérifier » avec la question à se poser. La recommandation de l'agent est un avis : la décision est un clic de l'utilisateur, enregistrée avec sa note et le fait qu'elle suive ou non l'avis. Un no-go passe le projet en « Abandonné ». L'outil n'est proposé qu'aux projets d'un soumissionnaire (et refusé aux autres, même si le modèle l'appelait).

**Mon entreprise** : un profil par compte, donné à l'agent dans ses consignes, avec la règle de n'utiliser que ce qui y est écrit.

**Rappels** : pour l'instant, à l'écran : le tableau de bord liste les échéances non faites des 30 prochains jours et celles en retard, la liste des projets montre l'échéance la plus proche et un badge « À valider ». Le worker envoie aussi un récapitulatif quotidien par e-mail (voir « Production : choix techniques »). Les dates sans fuseau sont lues à l'heure du serveur (variable `TZ`).

## Comptes et confidentialité

Plico est prévu pour plusieurs entreprises à la fois : chaque projet appartient à un compte (`projects.owner_id`), et **toute** route qui touche une donnée (projet, document, PDF, conversation, proposition, tâche, document rédigé) vérifie d'abord qu'elle appartient au compte connecté. Sinon la réponse est 404, pas 403 : on ne révèle même pas que la donnée existe. Un test parcourt toutes ces routes avec un second compte. « Mon entreprise » et les rappels sont aussi propres à chaque compte.

- **Mots de passe** : jamais stockés, seulement leur haché scrypt avec un sel aléatoire (bibliothèque standard de Python). Comparaison en temps constant ; un e-mail inconnu prend le même temps qu'un connu, et le message d'erreur ne dit pas lequel des deux est faux. Après 5 échecs en 15 minutes pour un même e-mail, pause de 15 minutes.
- **Sessions** : jeton aléatoire dans un cookie `HttpOnly` (illisible par le JavaScript de la page) et `SameSite=Lax` (non envoyé par les formulaires d'autres sites, ce qui protège des requêtes forgées) ; `Secure` en ligne (`PLICO_SECURE_COOKIES=1`). La base ne garde que le haché du jeton : une fuite de la base ne donne accès à aucun compte. Changer de mot de passe déconnecte les autres appareils.
- **Mot de passe oublié** : lien par e-mail, valable 1 heure et utilisable une seule fois ; un nouveau lien annule le précédent ; 3 demandes par heure au plus. La réponse est la même que l'adresse ait un compte ou non, et l'e-mail part après la réponse : ni le message ni le temps de réponse ne révèlent qui est inscrit. Le jeton (haché en base) est après le `#` du lien : le navigateur ne l'envoie jamais au serveur dans l'adresse (ni journaux, ni en-tête Referer). Le nouveau mot de passe déconnecte tous les appareils. Sans serveur d'e-mails, le lien est écrit dans le journal ; un administrateur peut aussi en créer un : `python -m plico reset-password email`.
- **Double authentification** (`plico/twofactor.py`, norme TOTP, RFC 6238, codée sans bibliothèque et vérifiée sur les valeurs de référence de la norme) : dans « Mon compte », QR code à scanner (généré sur le serveur, aucun service extérieur), puis un premier code pour confirmer. Le secret est chiffré en base avec `PLICO_SECRET_KEY` (sans elle, l'activation est refusée) ; un décalage d'horloge de 30 s est toléré ; un code ne sert qu'une fois (un code intercepté ne peut pas être rejoué). À l'activation, les autres appareils sont déconnectés (leurs sessions n'ont pas passé le code) et 8 codes de secours sont montrés une seule fois (hachés en base, chacun à usage unique, son emploi est noté au journal). À la connexion, un mauvais code compte comme un mauvais mot de passe. Retirer la protection demande le mot de passe ET un code. Le lien « mot de passe oublié » change le mot de passe sans connecter : il faut encore le code, sinon une boîte e-mail piratée suffirait. Obligatoire pour l'administration (`PLICO_ADMIN_2FA`, actif par défaut). Téléphone et codes de secours perdus : `python -m plico disable-2fa email` sur le serveur, après avoir vérifié l'identité de la personne.
- **Invitations** : code à usage unique (`PLICO-XXXX-XXXX-XXXX`), valable 14 jours, haché en base et montré une seule fois ; il est consommé dans la même transaction que la création du compte.
- **Quotas** (par compte et par jour, réglables dans `.env`) : requêtes à l'IA (questions, agent, fiches), pages importées par jour, pages stockées au total. Vérifiés avant l'action (refus 429 avec un message clair), comptés après la réussite : une panne du fournisseur ne consomme pas de quota. L'administrateur n'en a pas, ni un compte qui utilise sa propre clé d'IA (pour les requêtes à l'IA).
- **Suppression du compte** : avec le mot de passe ; projets, documents, index, conversations, suivi, documents rédigés et fichiers PDF sont effacés.
- **Appareils connectés** (« Mon compte ») : navigateur, adresse IP, date de connexion et dernière activité de chaque session ; en déconnecter une, ou toutes les autres. La liste ne contient jamais de jeton.
- **Export des données** (« Mon compte ») : un ZIP avec `donnees.json` (compte, entreprise, projets, conversations, fiches, suivi, propositions, documents rédigés, pièces, veille, consommation, journal de sécurité) et les fichiers déposés. Ni haché de mot de passe, ni jeton, ni clé d'IA.
- **Conditions** : l'inscription demande d'accepter les conditions d'utilisation et la politique de confidentialité (`/legal/conditions`, `/legal/confidentialite`), date enregistrée. L'éditeur est l'auto-entrepreneur qui exploite Plico au Maroc (identifiants publiés, droit marocain, tribunaux de Casablanca, loi 09-08 et CNDP). Contact publié : zsrtechnum@gmail.com (ville seule, pas d'adresse complète). Restent surlignés : le fournisseur d'IA et les numéros de déclaration et d'autorisation de transfert de la CNDP, à obtenir avant d'ouvrir au public. Une relecture par un juriste reste conseillée.
- **Administration** (page « Administration », administrateurs seulement) : liste des comptes avec projets, pages, requêtes à l'IA du jour et sessions ; **désactiver** un compte (déconnecté partout, plus de connexion possible, données gardées) ou le réactiver ; créer un **lien de nouveau mot de passe** à transmettre soi-même ; invitations ; **journal de sécurité**. Un administrateur ne peut pas désactiver son propre compte, et ne voit jamais le contenu des projets.

## Sécurité

| Attaque | Protection |
| --- | --- |
| Deviner un mot de passe | 5 échecs par e-mail en 15 min, puis pause ; 30 essais par adresse IP en 15 min ; mots de passe courants, trop répétitifs ou égaux à l'e-mail refusés (10 à 200 caractères) |
| Mot de passe volé (fuite, hameçonnage) | Double authentification : sans le code du téléphone, le mot de passe ne suffit pas ; obligatoire pour l'administration |
| Inscriptions ou demandes de lien en masse | 10 inscriptions, 5 demandes de lien et 5 demandes d'accès par heure et par adresse IP ; 1 500 requêtes par 5 min et par adresse sur l'API ; champ piège invisible sur le formulaire de demande d'accès |
| Adresse IP falsifiée pour échapper aux limites | Derrière le proxy, seule l'adresse ajoutée par le proxy (la plus à droite de `X-Forwarded-For`) est retenue ; celles que le visiteur écrit lui-même sont ignorées (`plico/protect.py`) |
| Requête forgée depuis un autre site (CSRF) | Cookie `SameSite=Lax`, et toute requête qui modifie quelque chose est refusée si le navigateur la déclare venue d'un autre site (`Sec-Fetch-Site`, `Origin`, y compris l'origine `null`) |
| Injection de code dans la page (XSS) | Tout texte venu de l'extérieur (documents, avis, e-mails, réponses de l'IA, saisies) passe par `esc()` avant affichage ; liens limités à `http(s)://` ; `Content-Security-Policy` stricte : `script-src 'self'`, aucun script ni `onclick` écrit dans les pages (`/assets/app.js`, `/assets/landing.js`), donc un texte piégé qui passerait l'échappement ne s'exécuterait pas ; cookie `HttpOnly` |
| Consignes cachées dans un document (injection de prompt) | Le texte des documents est présenté au modèle comme une donnée, jamais une consigne ; l'agent n'a que des outils de lecture, et chacune de ses propositions attend la validation de l'utilisateur ; ses réponses sont affichées comme du texte (pas de lien ni d'image chargée : `img-src 'self'`), donc rien ne peut être envoyé ailleurs à l'insu de l'utilisateur |
| En-têtes ajoutés dans un e-mail | Nom, organisation et pays d'une demande d'accès débarrassés des retours à la ligne et caractères de contrôle avant de servir d'objet d'e-mail |
| Écoute ou détournement de la connexion | HTTPS imposé au navigateur (`Strict-Transport-Security`) et cookie `Secure` dès que `PLICO_PUBLIC_URL` est en `https://` |
| Fichier piégé | Contenu réel vérifié (premiers octets : un « .pdf » doit être un PDF), fichiers vides refusés, 50 Mo au plus ; noms de fichiers jamais utilisés tels quels sur le disque |
| Requête énorme | 2 Mo au plus (55 Mo pour les envois de fichiers) : refus 413 avant lecture si la taille est annoncée, sinon pendant la lecture (envoi « par morceaux ») ; Caddy borne aussi la taille |
| Accès aux données d'un autre compte | Chaque route vérifie le propriétaire, réponse 404 ; testé route par route |
| Compte volé | Appareils visibles et déconnectables ; changer de mot de passe ou le réinitialiser déconnecte partout ; l'administrateur peut désactiver le compte |
| Pages mises en cache | `Cache-Control: no-store` sur l'API ; `Permissions-Policy`, `Cross-Origin-Opener-Policy` |

- **Journal de sécurité** (`audit_log`) : connexions et refus, inscriptions, changements et réinitialisations de mot de passe, sessions fermées, comptes désactivés, exports, invitations, clés d'IA. Jamais de mot de passe, de jeton ni de clé. Un mauvais mot de passe sur un compte désactivé reste « E-mail ou mot de passe incorrect » : on ne révèle pas l'état du compte à qui ne connaît pas le mot de passe.
- **Ménage automatique** (worker, toutes les 6 heures) : journal de sécurité après un an, consommation après 400 jours, alertes e-mail après un an, tâches terminées après 30 jours, sessions et liens expirés.
- **Erreurs** : chaque réponse en erreur a un message en français, y compris les erreurs du framework (route inconnue, méthode non permise…). Dans la page : messages selon le code (413, 429, 502 à 504), bandeau quand la connexion internet est coupée, bouton « Réessayer » sur les pages qui n'ont pas pu se charger.
- **Audit du 2026-12-08** : toutes les routes passées en revue (propriétaire vérifié partout, y compris pour les identifiants envoyés dans le corps des requêtes), requêtes SQL toutes paramétrées, aucun téléchargement vers une adresse choisie par un utilisateur (pas de SSRF), jetons de session et de réinitialisation hachés, à usage unique et expirants, dépendances sans faille connue (`pip-audit`), aucun secret dans l'historique Git. Corrigés ce jour : adresse IP falsifiable derrière le proxy, taille des envois « par morceaux », scripts écrits dans les pages, HSTS absent, cookie `Secure` dépendant d'une variable oubliable, retours à la ligne dans l'objet d'un e-mail.
- **Limites** : les compteurs par adresse IP sont en mémoire, propres à un processus serveur (suffisant avec un seul serveur ; au-delà, à mettre en base ou dans Redis).
- **Fournisseur d'IA** : les documents sont envoyés au fournisseur configuré. L'offre gratuite de Gemini autorise Google à utiliser ces contenus pour améliorer ses produits : pour des dossiers de clients, utiliser une offre payante (quel que soit le fournisseur).

## Mise en ligne sur Railway

Railway construit l'image Docker depuis le dépôt GitHub et la redéploie à chaque push sur `main`. Deux différences avec un serveur à soi, d'où deux services extérieurs :

- un disque Railway (volume) ne s'attache qu'à un seul service, et l'application et le worker lisent les mêmes fichiers : les fichiers vont donc dans **Cloudflare R2** (stockage objet compatible S3) ;
- Railway bloque le SMTP sortant sur ses offres Free, Trial et Hobby : les e-mails partent par l'**API HTTPS de Brevo**.

| Service Railway | Configuration | Rôle |
| --- | --- | --- |
| `app` | `railway/app.json` | Application web ; applique les migrations au démarrage ; contrôle de santé `/healthz` |
| `worker` | `railway/worker.json` | Import et OCR, fiches, veille, alertes, rappels par e-mail |
| `backup` | `railway/backup.json` | Chaque nuit à 2 h (UTC) : `pg_dump` de la base dans R2, gardé 14 jours, puis s'arrête |
| Base | modèle « pgvector » de Railway | PostgreSQL avec pgvector, joint par le réseau privé |

Caddy n'est pas utilisé : Railway fournit le HTTPS et le nom de domaine.

**Démarrage en un seul service (essai, sans R2 ni Brevo).** `railway.json`, à la racine, est la configuration lue par défaut : un service unique fait tourner l'application ET le worker (sans `--no-worker`), avec un disque Railway monté sur `/app/data` pour les PDF (`PLICO_STORAGE=local`, et `RAILWAY_RUN_UID=0` pour que le conteneur puisse écrire sur ce disque). Pas d'e-mails : les liens d'invitation et de mot de passe s'affichent dans l'administration ou dans le journal. Pas de sauvegarde automatique vers R2 : activer les sauvegardes du disque de la base dans Railway en attendant. Pour passer à la configuration complète ci-dessous, créer R2 et Brevo, puis régler sur ce service *Config file path* : `railway/app.json`, ajouter les services `worker` et `backup`, et passer `PLICO_STORAGE` à `s3` (les PDF déjà déposés sont à recopier dans R2).

**1. Cloudflare R2.** Créer deux buckets **privés** (aucun accès public : Plico sert lui-même les fichiers, après avoir vérifié le compte) : `plico` pour les fichiers, `plico-sauvegardes` pour les sauvegardes. Pour des dossiers de clients, choisir la juridiction ou la localisation Europe, la même pour les deux : un bucket sous juridiction UE répond à une autre adresse (`https://<id-du-compte>.eu.r2.cloudflarestorage.com`). Créer un jeton d'API R2 « Lecture et écriture d'objets » limité à ces deux buckets, et noter l'identifiant de clé, le secret et l'adresse `https://<id-du-compte>.r2.cloudflarestorage.com`.

**2. Brevo.** Créer un compte, authentifier le domaine d'envoi (enregistrements SPF, DKIM et DMARC dans le DNS, sinon les e-mails finissent en indésirables), puis créer une clé d'API.

**3. Railway.** Nouveau projet ; ajouter la base avec le modèle « pgvector » ; ajouter trois services depuis le dépôt GitHub, et pour chacun, dans *Settings*, régler *Config file path* : `railway/app.json`, `railway/worker.json`, `railway/backup.json`. Railway refuse désormais ces fichiers sur un service neuf : y recopier à la main la commande de démarrage, la planification et la politique de redémarrage **avant** de relier le dépôt, sinon le service lance une seconde copie de l'application. Choisir une région en Europe. Dans *Networking* du service `app` : générer un domaine `*.up.railway.app` ou ajouter le sien : Railway donne un enregistrement CNAME (trafic) et un TXT (`_railway-verify`, vérification) à créer dans le DNS. Chez Cloudflare, laisser le CNAME en « DNS only » (nuage gris) : Plico fait confiance à un seul proxy pour lire l'adresse des visiteurs. Régler ensuite `PLICO_PUBLIC_URL` sur ce domaine.

**4. Variables**, communes aux trois services (*Shared Variables*) :

| Variable | Valeur |
| --- | --- |
| `DATABASE_URL` | Référence à la base, par exemple `${{pgvector.DATABASE_URL}}` (nom du service de la base) |
| `PLICO_SECURE_COOKIES` | `1` (automatique si `PLICO_PUBLIC_URL` commence par `https://`) |
| `PLICO_PROXY_HOPS` | `1` (par défaut) : nombre de proxys devant Plico ; voir la vérification de l'étape 5 |
| `PLICO_DB_POOL_SIZE` | `20` (par défaut) : connexions à la base gardées ouvertes par chaque processus du serveur web |
| `PLICO_WEB_WORKERS` | `2` dans l'image Docker, `1` en local : processus du serveur web. Prévoir `PLICO_WEB_WORKERS × PLICO_DB_POOL_SIZE` connexions, plus le worker, sous la limite de PostgreSQL (`max_connections`, environ 100 sur Railway) |
| `PLICO_LLM_MAX_CONCURRENT` | `8` (par défaut) : appels simultanés au fournisseur d'IA par processus ; au-delà, les analyses attendent leur tour (60 s au plus) |
| `PLICO_PUBLIC_URL` | L'adresse du site, `https://…` |
| `PLICO_SECRET_KEY` | Générée avec `python -m plico secret-key` |
| `PLICO_ADMIN_2FA` | `1` (par défaut) : double authentification obligatoire pour l'administration ; `0` pour la désactiver (déconseillé) |
| `TZ` | Le fuseau des heures de rappel et de veille, par exemple `Africa/Ouagadougou` (sinon UTC) |
| `LLM_*`, `EMBEDDING_*`, clés d'IA | Comme en local, avec une **offre payante** |
| `PLICO_STORAGE` | `s3` |
| `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | Ceux de R2 (étape 1) |
| `S3_BACKUP_BUCKET` | `plico-sauvegardes` |
| `BREVO_API_KEY`, `MAIL_FROM` | La clé de Brevo, et l'expéditeur, par exemple `Plico <rappels@ton-domaine.com>` |
| `PLICO_ALERT_ADDRESS`, `IMAP_*` | Facultatif : boîte des alertes e-mail des portails (le port IMAP 993 n'est pas bloqué) |
| `SENTRY_DSN` | Facultatif, conseillé : l'adresse « DSN » d'un projet Python sur sentry.io (offre gratuite). Chaque erreur inattendue y arrive, et Sentry prévient par e-mail |
| `SENTRY_ENVIRONMENT` | `production` (par défaut) ; par exemple `essai` pour un second déploiement |

**5. Premier administrateur et vérification**, dans le conteneur de l'application (`railway ssh`, service `app`) :

```bash
python -m plico check-storage           # écrit, relit et efface un fichier d'essai dans les deux buckets ; dit par où partent les e-mails
python -m plico create-admin ton@email
```

Puis connecte-toi, active la double authentification (« Mon compte » : l'administration l'exige), et ouvre « Administration > Journal de sécurité » : l'adresse IP de ta connexion doit être la tienne. Si toutes les connexions affichent la même adresse (celle d'un proxy interne), règle `PLICO_PROXY_HOPS=2`.

**6. Surveillance** : dans « Administration > État du service », tout doit être au vert une fois le worker démarré. Ajoute ensuite une surveillance extérieure, qui prévient même quand tout Railway est arrêté : un moniteur gratuit (UptimeRobot, Better Stack…) qui appelle `https://ton-domaine/healthz` toutes les 5 minutes et t'envoie un e-mail si la réponse n'est pas `{"ok": true}` (cette adresse vérifie aussi la base). Pour être prévenu des erreurs, renseigne `SENTRY_DSN`.

**Restaurer une sauvegarde** : télécharger le fichier `db/plico-db-AAAA-MM-JJ_HHMM.dump` depuis R2, puis, depuis un poste qui a le client PostgreSQL 18 : `pg_restore --clean --if-exists --no-owner -d "<DATABASE_PUBLIC_URL de la base>" plico-db-AAAA-MM-JJ_HHMM.dump`. Les fichiers, eux, sont déjà dans R2. Si la base est en PostgreSQL 16 ou 17, `pg_restore` signale une erreur sur `transaction_timeout` (un réglage apparu en version 18) : elle est sans conséquence, tout le reste est restauré.

## Mise en production sur un serveur (Docker Compose)

Sur un serveur Linux avec Docker (Hetzner, OVH, Scaleway…), et un nom de domaine qui pointe vers lui :

```bash
git clone https://github.com/SotissiRZ/Plico.git && cd Plico
cp .env.example .env
#   À remplir dans .env :
#   - clés d'IA : offre payante (l'offre gratuite de Gemini peut utiliser les documents envoyés) ;
#   - POSTGRES_PASSWORD (long, aléatoire), PLICO_DOMAIN, PLICO_PUBLIC_URL ;
#   - PLICO_SECRET_KEY : docker compose -f docker-compose.prod.yml run --rm app python -m plico secret-key ;
#   - SMTP_* (ou BREVO_API_KEY et MAIL_FROM) pour les e-mails.
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml exec app python -m plico create-admin ton@email
```

| Service | Rôle |
| --- | --- |
| `caddy` | Seul service joignable depuis Internet (ports 80 et 443). Certificat HTTPS obtenu et renouvelé automatiquement, HSTS, transmission en flux des étapes de l'agent, PDF jusqu'à 55 Mo. |
| `app` | L'application web (`--proxy` : derrière Caddy). Applique les migrations au démarrage. Cookie de session `Secure`. |
| `worker` | Import et OCR, fiche, rappels par e-mail. Démarre une fois l'application prête. |
| `db` | PostgreSQL + pgvector, sur le réseau interne seulement. |
| `backup` | Chaque jour : `pg_dump` de la base et archive des PDF dans `./backups`, gardés 14 jours. |

**Sauvegardes** : copier aussi `./backups` hors du serveur (stockage objet, autre machine) : une sauvegarde sur la même machine ne protège pas de sa panne. Restaurer :

```bash
docker compose -f docker-compose.prod.yml exec -T db pg_restore -U ao -d ao --clean --if-exists < backups/plico-db-AAAA-MM-JJ_HHMM.dump
docker compose -f docker-compose.prod.yml run --rm -v "$PWD/backups:/backups" --entrypoint sh app -c "tar -xzf /backups/plico-pdfs-AAAA-MM-JJ_HHMM.tar.gz -C /app/data"
```

Vérifié en local : composition complète avec Caddy (domaine `localhost`), HTTPS, connexion, import traité par le worker, recherche, et commandes de sauvegarde.

## Veille des appels d'offres

Dans la barre latérale, « Veille des appels d'offres » : active la veille, choisis tes pays (Maroc et 23 pays ou régions d'Afrique francophone), ajoute des mots-clés si besoin. Le tri se fait sur ta présentation dans « Mon entreprise ». Chaque matin (`PLICO_VEILLE_HOUR`, 6 h par défaut), le worker collecte les nouveaux avis puis les note pour chaque compte ; « Lancer la veille maintenant » le fait tout de suite. Tant qu'aucun compte n'a activé la veille avec un profil rempli, le passage du matin ne collecte rien : aucun appel au modèle ni aux embeddings pour personne. En ligne de commande : `python -m plico veille --user ton@email`.

**E-mail du matin** : après la veille quotidienne, les meilleurs nouveaux avis (note de 50 ou plus, 10 au plus) avec leur note, leur date limite, la raison principale et le premier point bloquant. Un avis n'est envoyé qu'une fois ; pas d'e-mail un matin sans bon avis, ni pour une veille lancée à la main. Désactivable dans les réglages de la veille.

**« Créer le projet »** sur un avis : le projet reprend le titre, la référence, l'acheteur et la date limite ; l'avis officiel devient son premier document (les pages du Quotidien qui le concernent, ou le texte complet de l'avis de la Banque mondiale mis en PDF), indexé en arrière-plan, puis la fiche de synthèse se lance. Deux tâches sont ajoutées au suivi : la date limite de dépôt et « Obtenir le dossier d'appel d'offres complet (DAO) » : l'avis seul ne suffit pas pour répondre. Un second clic ouvre le projet au lieu d'en créer un autre. C'est un clic de l'utilisateur : pas de proposition à valider.

**Sources** (`plico/veille.py`), choisies parce qu'elles l'autorisent :

| Source | Accès | Lecture |
| --- | --- | --- |
| Banque mondiale | API publique, sans clé | Avis publiés depuis le dernier passage (14 jours au premier), sans les attributions |
| Burkina Faso, Quotidien des marchés publics (DGCMEF) | PDF officiel, liste publique | Le modèle lit le bulletin et relève les avis ouverts (pas les résultats) avec leur page ; Plico vérifie que la référence et la date limite sont bien sur cette page, sinon l'avis est marqué « à vérifier » |

Ne sont **pas** collectés directement : le portail marocain des marchés publics et la Banque africaine de développement refusent les accès automatiques (réponse 403) ; Plico ne contourne pas un refus. Leurs avis arrivent par leurs **alertes e-mail** (ci-dessous).

**Alertes e-mail des portails** (`plico/alerts.py`) : les portails qui n'ouvrent pas leurs données (Maroc, Sénégal, Côte d'Ivoire…) envoient des alertes à leurs abonnés.
- Chaque compte a sa propre adresse, `alertes+<code>@ton-domaine.com` (code aléatoire de 12 caractères, renouvelable si l'adresse a été divulguée) : on y abonne le portail, ou on y fait suivre ses alertes. Le worker relève la boîte (IMAP, toutes les 10 minutes) et range chaque e-mail chez le compte dont le code figure dans le destinataire ; un e-mail sans code connu est ignoré.
- Sans boîte configurée : « Coller une alerte » (texte, ou fichier `.eml`) dans la page Veille.
- Le modèle extrait les avis ; le code vérifie que la référence (ou le titre) figure dans l'e-mail, ne garde que des liens présents dans l'e-mail, et un pays de la liste. Le texte de l'e-mail est une donnée, jamais une consigne.
- Les avis d'une alerte sont **privés** : visibles du seul compte qui l'a reçue (et notés même hors de ses pays visés, puisqu'il s'y est abonné), avec leur expéditeur. Un même e-mail n'est lu qu'une fois, et un même avis reçu deux fois n'est enregistré qu'une fois. Si le modèle est momentanément indisponible, l'e-mail reste non lu et sera relu au passage suivant.
- Essai réel : une alerte au format du portail marocain, trois avis : les trois extraits, références et dates exactes, liens gardés quand l'e-mail en donnait. Constat du premier essai : le site de la DGCMEF n'a pas publié de Quotidien depuis le n° 4514 (21 octobre 2026) ; la Banque mondiale publie surtout des missions de conseil, et peu d'avis par pays. Le vrai volume est dans les bulletins nationaux.

**Collecte polie** : `robots.txt` lu et respecté (site en panne : rien n'est lu), identité déclarée (`User-Agent: Plico/0.1`), une seconde entre deux requêtes. Une source en panne n'arrête pas les autres ; son erreur s'affiche sous la liste des avis. Les avis sont communs à tous les comptes (une seule collecte), le tri est propre à chacun.

**Tri en deux temps**, pour que le coût reste bas :
1. Sans IA générative : pays visés, avis encore ouverts, puis proximité de sens entre le profil et chaque avis (embeddings ; seuls le titre et le début de l'avis, par lots courts, pour rester sous les quotas par minute des offres gratuites).
2. Le modèle ne note que les 20 avis les plus proches (par lots de 10) : note sur 100, raisons, points bloquants. Un avis déjà noté ne l'est plus. Le tri d'un compte utilise sa clé d'IA personnelle s'il en a une ; « Lancer la veille maintenant » compte pour une requête à l'IA.

## Dossier de réponse

**Mes pièces** (barre latérale) : les documents permanents de l'entreprise (registre du commerce, statuts, attestations fiscale, sociale et judiciaire, agréments, attestations de bonne exécution, CV, états financiers, assurances, cautions, RIB), en PDF, image, Word ou Excel (20 Mo par pièce, 300 Mo par compte), avec leur date de délivrance et, s'il y a lieu, d'expiration. Ils sont rangés avec les PDF des projets (même volume Docker, mêmes sauvegardes), à part pour chaque compte ; la suppression du compte les efface.

**Onglet Dossier** (projets où l'on répond) : pour chaque pièce de la checklist, les documents qui la fournissent : pièces permanentes, documents rédigés dans Plico, fichiers propres à ce marché (offre financière signée, caution…). Une pièce peut en demander plusieurs : le nombre est lu dans l'exigence (« trois (03) attestations de bonne exécution », « les 3 derniers bilans », « deux CV ») et se corrige à la main. Chaque document est vérifié séparément ; la pièce n'est « fournie » que si le nombre de documents valables et confirmés est atteint, sinon elle est « incomplète » (« 2 sur 3 ») ou signale le document périmé.
- « Préparer avec l'IA » **suggère** les rapprochements (plusieurs documents par pièce si besoin) ; une nouvelle suggestion ne touche jamais une pièce où l'utilisateur a déjà choisi ; seuls des identifiants réels sont retenus, et chaque suggestion reste « à confirmer » tant que l'utilisateur ne l'a pas validée ou changée. Pour une pièce sans document, le modèle dit quoi faire (« à demander à la banque », « à rédiger et signer »).
- La **validité est calculée par le code** (`plico/dossier.py`) : « datant de moins d'un an », « de moins de trois (03) mois » est lu dans l'exigence ; la pièce doit être délivrée après la date limite moins cette durée, et ne pas expirer avant la date limite. Sinon : « plus valable au dépôt », avec la date qu'il faudrait.
- **Prêt à déposer** quand toutes les pièces sont fournies, valables, confirmées, et toutes les tâches faites ; sinon la liste de ce qui bloque.
- **Télécharger le dossier (ZIP)** : un bordereau des pièces (Word), puis les documents numérotés dans l'ordre de la checklist (02a, 02b… quand une pièce en a plusieurs ; documents rédigés en Word, sans citations).
- **Marquer comme déposé** : l'utilisateur déclare son dépôt, le projet passe en « Soumis ». Plico ne dépose jamais lui-même : signature, cachet, originaux et mode de dépôt restent de sa responsabilité.
- L'agent voit l'état du dossier (outil `consulter_suivi`) : « qu'est-ce qui manque à mon dossier ? ».

## Test de charge

Pour savoir combien de personnes Plico sert en même temps, et surtout ce qui casse en premier :

```bash
# une base DÉDIÉE (la commande refuse une base qui contient de vrais comptes)
docker run -d --rm --name plico-charge-db --tmpfs /var/lib/postgresql/data -p 5435:5432 \
  -e POSTGRES_USER=ao -e POSTGRES_PASSWORD=ao -e POSTGRES_DB=ao_charge pgvector/pgvector:pg16
python -m plico load-test --database-url postgresql://ao:ao@localhost:5435/ao_charge --users 80 --duration 60
```

La commande lance un faux fournisseur d'IA (il répond en 8 s en moyenne, comme un vrai modèle, et ne coûte rien), puis le vrai serveur avec ses 2 processus, branché dessus. Elle crée ensuite des comptes de test et fait agir chaque utilisateur simulé comme une personne pressée : tableau de bord, ouverture d'un projet, question à l'agent (20 % des actions), avec moins de 2 s entre deux clics. Chacun a sa propre adresse IP, comme en vrai, sinon les freins par adresse les arrêteraient tous ensemble. Le rapport donne, par action, la médiane, le 95e centile, le maximum et les échecs par cause ; les comptes de test sont effacés à la fin. Options : `--users`, `--duration`, `--ramp` (arrivée étalée), `--workers`, `--agent-share`, `--ai-delay`.

Elle ne vise jamais le site en ligne : elle paierait l'IA, et tous les utilisateurs simulés viendraient de la même adresse.

**Ce que le premier test a trouvé** (80 utilisateurs, 60 s, sur un portable) :

| | Avant | Après |
|---|---|---|
| Requêtes servies | 1 301 | 2 883 |
| Échecs | 15,8 % (« Plico est très sollicité ») | 0 % |
| Ouverture d'un projet, 95e centile | 26 s | 1,2 s |
| Connexion, 95e centile | 22 s | 1,8 s |

Trois causes, corrigées une à une, chaque fois vérifiées par un nouveau test :

1. **Interblocage entre la réserve de connexions et les fils du serveur.** Le code synchrone de FastAPI tourne dans 40 fils par processus. Les requêtes qui attendaient une connexion occupaient ces fils ; celles qui en avaient une n'avaient plus de fil pour s'exécuter ; tout se figeait jusqu'au délai de 10 s. Remède : au plus autant de requêtes dans la dépendance `db` que de connexions dans la réserve (`max_concurrency`), les suivantes attendent sans occuper de fil.
2. **L'agent gardait deux connexions pendant toute la conversation** : celle de la requête (rendue seulement après la fin du flux) et la sienne, alors qu'il passe l'essentiel de son temps à attendre le modèle. Désormais la connexion de chaque requête est rendue dès la fin de sa fonction (`scope="function"`), et l'agent emprunte une connexion le temps d'un outil (recherche, lecture de page…), puis la rend. Même chose pour la question simple (`/ask`).
3. **Les conversations avec l'IA occupaient les fils des pages.** Elles ont maintenant leurs propres fils (48 par processus) ; celles en trop attendent leur tour sans rien bloquer d'autre.

À 150 utilisateurs simulés : 0,1 % d'échecs (coupures réseau côté client), pages au 95e centile en 2,6 s. La limite suivante est l'IA : 16 appels simultanés (2 processus × `PLICO_LLM_MAX_CONCURRENT`), soit environ 2 réponses par seconde avec un modèle qui répond en 8 s ; au-delà, les questions attendent leur tour, puis, après 60 s, reçoivent un message clair. En vrai, ce plafond dépend surtout du quota de votre fournisseur d'IA. Ces utilisateurs simulés cliquent toutes les 1 à 2 s : une vraie personne lit, réfléchit, tape ; 150 utilisateurs simulés représentent donc bien plus de 150 personnes réelles.

L'outil a aussi corrigé ses propres erreurs de mesure : chaque client HTTP rechargeait les certificats racines (une demi-seconde de calcul qui gelait tous les autres), et, sous Windows, arrêter le serveur laissait ses processus enfants tourner, jusqu'à saturer PostgreSQL. Même défaut, en plus doux, dans l'image Docker : `sh -c` ne transmettait pas le signal d'arrêt au serveur, coupé net à chaque redéploiement ; un `exec` le laisse finir ses requêtes.

## Production : choix techniques

- **Freins anti-abus partagés** (`plico/accounts.py`, table `rate_limits`) : connexion, inscription, mot de passe oublié, réinitialisation, demandes d'accès et échecs de connexion par e-mail sont comptés dans PostgreSQL, en tranches de temps (fenêtre glissante à 1/15 près). Tous les processus du serveur partagent donc les mêmes compteurs, et un redémarrage ne les remet pas à zéro. Les adresses IP et les e-mails n'y sont gardés que sous forme d'empreinte (sha256), et les compteurs expirés sont effacés chaque nuit. Seul le frein général (1 500 requêtes par 5 minutes et par adresse) reste en mémoire, pour ne pas écrire en base à chaque clic.
- **Réserve de connexions** (`plico/db.py`, `psycopg_pool`) : le serveur web garde jusqu'à `PLICO_DB_POOL_SIZE` connexions ouvertes et les prête à chaque requête, au lieu d'en ouvrir une (plusieurs allers-retours, chiffrement TLS) à chaque clic ; chaque connexion est vérifiée avant d'être prêtée, pour survivre à un redémarrage de la base. Si aucune ne se libère en 10 s, la réponse distingue l'affluence (« Plico est très sollicité ») d'une base arrêtée. La suite de tests est passée de 4 min 30 à 1 min 55. La ligne de commande et le worker gardent des connexions directes. Au plus `PLICO_DB_POOL_SIZE` requêtes à la fois dans la dépendance `db` (les suivantes attendent sans occuper de fil), connexion rendue dès la fin de la fonction de la route, et l'agent n'emprunte la sienne que le temps d'un outil : voir « Test de charge ».
- **Plusieurs processus et file d'attente vers l'IA** (`plico/cli.py`, `plico/providers/chain.py`) : `plico serve --workers N` (ou `PLICO_WEB_WORKERS`) lance N processus du serveur web, chacun avec sa propre réserve de connexions ; un processus occupé par une requête lente ne bloque plus les autres. Les appels au modèle d'IA passent par un sémaphore : au plus `PLICO_LLM_MAX_CONCURRENT` à la fois par processus, les suivants attendent leur tour plutôt que de déclencher une rafale de refus « quota dépassé » chez le fournisseur ; après 60 s d'attente, un message clair (« Plico est très sollicité ») remplace l'erreur brute.
- **Surveillance** (`plico/monitoring.py`) : trois niveaux. 1) Le journal : une ligne par requête lente (plus de 3 s) ou en erreur serveur, avec le modèle de la route (`/api/projects/{project_id}`) et non l'adresse exacte, qui peut contenir un code. 2) La page « Administration > État du service » : le worker écrit son signe de vie dans la base chaque minute ; la page signale un worker silencieux depuis 5 min, une tâche en attente depuis 5 min, les échecs des 24 dernières heures, une base proche de sa limite de connexions et les erreurs des sources de veille. 3) Sentry, si `SENTRY_DSN` est renseignée : exceptions et lignes ERROR du journal (serveur web et worker). Rien de personnel n'y part : ni en-têtes, ni cookies, ni corps ou paramètres de requête, ni variables locales (une clé d'IA pourrait s'y trouver), et toute adresse e-mail est remplacée par `[e-mail]` avant l'envoi.
- **Intégration continue** (`.github/`) : tests sur base réelle, `pip-audit`, syntaxe JavaScript et règle des tirets à chaque envoi ; Dependabot pour les mises à jour. Le contrôle des tirets désigne les caractères par leur code (`\x{2013}`, `\x{2014}`), pour ne pas se signaler lui-même.
- **File de tâches dans PostgreSQL** (`plico/jobs.py`) : la requête web vérifie ce qui se voit vite (PDF vide, abîmé ou protégé, taille, quota) puis met la tâche en file et répond `202` ; la page suit `/api/jobs/{id}`. Le worker prend les tâches avec `FOR UPDATE SKIP LOCKED` : plusieurs workers ne prennent jamais la même. Une tâche « en cours » depuis plus de 30 minutes (worker arrêté net) est reprise ; une panne passagère du fournisseur est réessayée une minute plus tard (3 essais au plus) ; une erreur définitive échoue aussitôt, avec le message que verrait l'utilisateur. Pas de Redis ni d'autre service : PostgreSQL suffit à cette échelle.
- **Rappels** (`plico/reminders.py`) : chaque jour après `PLICO_REMINDER_HOUR`, un e-mail par compte qui a des échéances en retard ou dans les 3 jours (désactivable dans « Mon compte »). La table `reminder_log` garantit un seul envoi par jour, même après un redémarrage. SMTP avec STARTTLS, ou API de Brevo.
- **Clé d'IA personnelle** (`plico/keys.py`) : vérifiée par un petit appel, puis chiffrée (Fernet) avec `PLICO_SECRET_KEY`, qui n'est que dans la configuration : une copie de la base seule ne livre aucune clé, et elle n'est jamais renvoyée au navigateur (4 derniers caractères seulement). Elle ne sert qu'à la génération ; la recherche garde le modèle de Plico, car tout l'index doit venir d'un seul modèle. Fournisseurs à adresse connue seulement : une adresse libre permettrait d'amener le serveur à appeler n'importe quelle machine, y compris de son réseau interne. Avec sa clé, pas de quota de requêtes à l'IA ; une clé refusée donne un message qui parle de *sa* clé.
- **Image Docker** : Python 3.13, Tesseract français, client PostgreSQL 18 (sauvegardes), fuseaux horaires, utilisateur sans droits d'administrateur, contrôle de santé (`/healthz`), port lu dans `PORT`. Rien de secret dans l'image (`.dockerignore`) : la configuration arrive par `.env` ou par les variables de Railway.
- **Stockage des fichiers** (`plico/storage.py`) : le code ne manipule que des clés (`12/rc.pdf`, `_entreprises/3/<aléatoire>.pdf`) ; `PLICO_STORAGE` choisit où elles vivent : un dossier (`data/pdfs`) ou un bucket compatible S3 (Cloudflare R2, avec boto3). Les clés reprennent la disposition du disque : un dossier local se recopie tel quel dans un bucket. Une clé qui sortirait du stockage (`..`, chemin absolu) est refusée. La lecture et l'OCR d'un PDF se font sur une copie locale temporaire, effacée ensuite. Un PDF envoyé attend sous `<projet>/.incoming/` : le worker, qui peut tourner sur une autre machine, l'y retrouve. Les fichiers sont servis par Plico (après vérification du compte), transmis par blocs depuis R2 : le bucket reste privé. Une panne du stockage donne « réessaie dans quelques minutes », et la tâche du worker est relancée.
- **E-mails** (`plico/mail.py`) : API de Brevo si `BREVO_API_KEY` est défini, sinon SMTP, sinon le journal. Un échec, quelle qu'en soit la cause, est une `OSError` : le rappel ou l'e-mail de veille est retenté au passage suivant.
- **Sauvegarde** (`plico/backup.py`, `python -m plico backup`) : `pg_dump` au format *custom*, rangé sous `db/` dans le bucket des sauvegardes (ou `backups/` en local), les plus anciennes que `BACKUP_KEEP_DAYS` supprimées. Sur Railway, un service planifié la lance chaque nuit.
- **En-têtes de sécurité** sur chaque réponse : `Content-Security-Policy` (scripts du site seulement, pas d'affichage dans un cadre), `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy` ; HSTS ajouté par Caddy.

## Choix techniques

- **Projet = périmètre** : un même PDF peut être dans deux projets (un document distinct par projet). La recherche filtre par projet ; avec ce filtre, pgvector ≥ 0.8 poursuit le parcours de l'index HNSW (`hnsw.iterative_scan`) pour ne pas renvoyer trop peu de résultats. Les fichiers sont rangés dans `data/pdfs/<projet>/`.
- **Un seul formulaire pour le public et le privé** : un marché privé n'a souvent ni caution provisoire ni ouverture des plis, mais une personne à contacter, une validité d'offre, des conditions de paiement et des garanties. Plutôt que deux formulaires, la fiche en a un seul qui couvre les deux : le modèle remplit ce qui existe, et détecte le secteur (avec sa source). L'affichage s'adapte : libellés (« Client », « Prestations demandées »…), cartes principales et exemples de questions propres au type de marché ; une carte vide qui ne concerne pas ce type est masquée. Les fiches restent comparables d'un projet à l'autre.
- **Fiche en lecture intégrale (contexte long) plutôt que par recherche (RAG)** : pour une question précise, chercher quelques passages suffit et coûte peu ; pour une fiche, il faut tout lire, sinon une information placée dans un article inattendu échappe (avec la recherche, la fiche ne lisait que 12 % d'un dossier de 200 pages). La fiche donne donc tout le dossier au modèle s'il tient dans sa fenêtre : taille estimée à 3 caractères par jeton (prudent, sans dépendre du découpage d'un fournisseur), 80 % de la fenêtre au maximum. Sinon, retour automatique à la recherche par champ, signalé dans l'interface. Seuls les passages cités sont conservés avec la fiche.
- **Fiche par sortie structurée** : au lieu d'un texte libre, le modèle doit remplir un schéma JSON imposé (classes Pydantic dans `plico/fiche.py`) : chaque champ a sa valeur recopiée, ses sources [n], ou `null` s'il est absent. Les passages sont trouvés par une recherche par champ (« caution provisoire », « date limite de remise des plis »…), pris à tour de rôle pour qu'aucun champ ne soit sacrifié. Le JSON est validé par Pydantic (rejeté s'il est mal formé), puis chaque chiffre et date est vérifié dans la source citée. La date normalisée (`iso`) n'est gardée que si elle correspond à la date recopiée : le code ne fait pas confiance aveuglément au modèle. Seules les valeurs citées et sans alerte peuvent compléter le projet. Le modèle reçoit la consigne de privilégier un avenant ou un rectificatif et de signaler la contradiction.
- **Conversation par reformulation** : la recherche ne connaît que la question qu'on lui donne, et « Et pour le lot 2 ? » ne contient pas le mot « caution ». Avant de chercher, le modèle réécrit donc la question pour qu'elle se comprenne seule, à partir des 3 derniers échanges. Cette version sert à la recherche et à la réponse, et l'interface l'affiche (« Compris comme : … »). L'historique sert seulement à comprendre la question, jamais de source : les faits viennent des passages retrouvés à chaque tour, cités et vérifiés. Si la reformulation échoue, la question précédente est ajoutée à la recherche. Le mode « Passages seuls » reste sans IA : chaque question y est prise telle quelle.
- **Un morceau reste sur une page** : la citation de page est exacte.
- **Recherche hybride** : les vecteurs comprennent les reformulations, les mots-clés retrouvent les termes exacts comme « caution provisoire ».
- **RRF** : fusionne deux classements dont les scores ne sont pas comparables.
- **Vecteurs normalisés** : nécessaire avec une dimension réduite à 768.
- **Réponse ancrée** : le modèle ne reçoit que les passages retrouvés, numérotés ; il doit citer [n] et dire qu'il ne sait pas si l'information n'y est pas. Seules les sources réellement citées sont affichées.
- **Température basse et réflexion légère** : on veut recopier fidèlement montants et dates, pas de créativité. Le modèle se change via `GENERATION_MODEL`.
- **Vérification sans IA des chiffres et dates** : chaque montant, nombre, pourcentage, date et heure de la réponse est recherché dans le passage cité, en tolérant les écritures équivalentes (« 25 000 » = « 25.000,00 », « 15/12/2026 » = « 15 décembre 2026 », « 10h00 » = « 10 heures », « 3 » = « trois »). Statuts : vérifié, présent dans une autre source (citation fausse), sans citation, introuvable. Elle détecte une valeur mal recopiée ou mal citée, mais pas une valeur juste attribuée au mauvais lot : la lecture du passage reste nécessaire.
- **Modèle de secours** : si le modèle principal est surchargé, trop lent ou à court de quota, la demande part aussitôt sur `LLM_FALLBACK_MODEL`, et le principal est évité pendant 10 minutes. Le dernier modèle de la liste a droit à une seconde tentative. Fonctionne avec n'importe quel fournisseur.
