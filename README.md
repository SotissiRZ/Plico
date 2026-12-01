# Plico

**Vos appels d'offres, sourcés et suivis.** Plico analyse les dossiers d'appels d'offres, côté soumissionnaire comme côté acheteur. Chaque appel d'offres est un **projet** qui regroupe ses documents ; les réponses citent le document et la page d'origine, et leurs chiffres sont vérifiés.

## Déjà en place

- Projets : un par appel d'offres, avec rôle (soumissionnaire ou acheteur), statut, référence, maître d'ouvrage, date limite ; recherche et questions limitées au projet ouvert
- Lecture des PDF page par page, avec OCR français pour les pages scannées
- Découpage qui conserve la page et l'article
- Indépendant du fournisseur d'IA : Gemini, Anthropic (Claude), OpenAI, xAI (Grok), Mistral, DeepSeek, Groq, OpenRouter, Ollama en local ou toute API compatible OpenAI, réglés dans `.env` (génération et embeddings séparément)
- Embeddings stockés dans PostgreSQL/pgvector
- Recherche hybride : vecteurs + plein texte français, fusionnés par Reciprocal Rank Fusion
- Vérification automatique des chiffres et dates de chaque réponse dans la source citée
- Interface web locale : liste des projets, création et suivi, documents par projet, questions, sources cliquables
- Réponse rédigée par le modèle à partir des seuls passages retrouvés, avec citations [n] vers fichier et page
- Marchés publics et privés : appels d'offres, consultations, demandes de prix ou de devis ; le type de marché est choisi ou détecté dans les documents
- Fiche de synthèse automatique : date limite, montants, lots ou prestations, pièces à fournir, critères, conditions de paiement, garanties, contact, points d'attention ; chaque champ cité et vérifié, et la date limite, la référence et le maître d'ouvrage complètent le projet
- Conversations : les questions s'enchaînent comme avec un chatbot (« et pour le lot 2 ? »), chaque conversation est enregistrée dans son projet
- Gestion des erreurs : messages clairs en français (fichier invalide, IA indisponible, base arrêtée…), sans jamais exposer de détail interne

## Feuille de route

Le projet sert aussi à apprendre l'IA agentique : il est construit étape par étape.

| Étape | Contenu | État |
| --- | --- | --- |
| 1. Projets | Un appel d'offres = un projet, documents et questions cloisonnés | Fait |
| 2. Fiche de synthèse | Extraction structurée (objet, lots, cautions, date limite, pièces, critères), chaque champ cité et vérifié | Fait |
| 3. Agent | Boucle agentique avec appel d'outils, indépendante du fournisseur, étapes visibles | À faire |
| 4. Actions | Checklist, rappels d'échéances, rédaction de documents, go / no-go, avec validation humaine | À faire |
| 5. Mise en ligne | Comptes, traitement en arrière-plan, stockage, hébergement, quotas, confidentialité | À faire |

## Installation

Prérequis : Python 3.11+ et Docker. Facultatif : Tesseract avec la langue française, pour lire les pages scannées (sans lui, ces pages sont signalées et ignorées).

```bash
python -m venv .venv
source .venv/bin/activate        # Windows : .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # puis choisis le fournisseur d’IA et mets sa clé dans .env
docker compose up -d
export PYTHONPATH=src            # Windows PowerShell : $env:PYTHONPATH="src"
python -m plico init-db
```

## Utilisation

### Interface web

```bash
python -m plico serve
```

Ouvre http://127.0.0.1:8000 : crée un projet, glisse les PDF du dossier dans l'onglet Documents (50 Mo maximum par fichier). La **fiche de synthèse** se génère alors toute seule (onglet Fiche, ouvert par défaut) et se met à jour à chaque ajout de documents ; un clic sur une pastille montre le passage source. Les champs vides du projet (type de marché, date limite, référence, maître d'ouvrage ou client) sont remplis depuis la fiche ; s'ils sont déjà remplis avec une autre valeur, la fiche propose de les remplacer. Ensuite, puis pose tes questions dans l'onglet Questions. Tu peux enchaîner les questions : l'assistant garde le fil, affiche la question telle qu'il l'a comprise, et les conversations précédentes restent accessibles dans la liste en haut. Les pastilles [n] renvoient vers le passage cité, et « Ouvrir à la page » ouvre le PDF à la bonne page. Le mode « Passages seuls » affiche la recherche brute, sans appel au modèle de génération. L'en-tête du projet reste fixe ; seule la conversation défile. Les sources de chaque réponse sont repliées (« Sources : … ») et le ✓ indique que tous les chiffres et dates ont été retrouvés dans la source citée. La suppression d'un projet se fait depuis « Modifier ».

Sur téléphone, les projets s'ouvrent avec le bouton ☰, et les options de question avec ⚙. Pour essayer depuis un téléphone sur le même Wi-Fi : `python -m plico serve --host 0.0.0.0`, puis ouvre `http://<adresse-IP-du-PC>:8000`. Il n'y a pas encore de comptes : n'utilise cette option que sur un réseau de confiance.

### Ligne de commande

```bash
python -m plico project-create "Maintenance informatique" --reference "AO 12/2026" --market public
python -m plico projects                                   # liste, avec les identifiants
python -m plico ingest chemin/vers/pdfs --project 1
python -m plico search "Quel est le montant de la caution provisoire ?" --project 1
python -m plico ask "Quel est le montant de la caution provisoire ?" --project 1
python -m plico chat --project 1                           # conversation dans le terminal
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

Ces tests n'appellent aucun service d'IA : ils utilisent de faux modèles locaux (et un faux serveur pour l'adaptateur compatible OpenAI). Ils suppriment les tables de cette base : utilise une base dédiée aux tests. Le test d'OCR est ignoré si Tesseract n'est pas installé.

## Taille des documents

Mesures avec Gemini (offre gratuite), sur des dossiers fictifs dont les informations clés sont dispersées :

| Dossier | Questions | Fiche de synthèse |
| --- | --- | --- |
| 50 pages (189 morceaux) | information retrouvée page 49, en 1 à 3 s | toutes les informations clés retrouvées et vérifiées |
| 200 pages (607 morceaux) | — | **lecture intégrale en 13 s** : les 7 informations clés retrouvées à la bonne page (1, 63, 118, 152, 177, 191, 199), toutes vérifiées |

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
