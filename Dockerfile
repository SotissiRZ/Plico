# Image de production de Plico : l'application web, le worker ou la sauvegarde (même image, autre commande).
FROM python:3.13-slim

# - OCR des pages scannées : Tesseract avec la langue française ;
# - fuseaux horaires (tzdata) : l'heure des rappels et de la veille suit la variable TZ ;
# - client PostgreSQL 18 (dépôt officiel de PostgreSQL) pour la sauvegarde : pg_dump doit être d'une
#   version au moins égale à celle du serveur, et la 18 sauvegarde aussi les serveurs plus anciens.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-fra tzdata curl ca-certificates \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
       https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
       > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-18 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PLICO_WEB_WORKERS=2

# Jamais en administrateur (root) : un utilisateur dédié, propriétaire des seuls fichiers de Plico
# (data/pdfs en stockage local ; avec R2, rien n'est gardé sur le disque du conteneur).
RUN useradd --create-home --uid 10001 plico \
    && mkdir -p /app/data/pdfs /app/backups \
    && chown -R plico /app/data /app/backups
USER plico

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz', timeout=4)"

# Application web derrière un proxy HTTPS (Caddy, ou celui de Railway) ; le worker est un autre
# conteneur. Le port vient de la variable PORT (fournie par Railway), sinon 8000. « exec » : le serveur
# remplace le shell et reçoit lui-même le signal d'arrêt, pour finir proprement les requêtes en cours.
CMD ["sh", "-c", "python -m plico init-db && exec python -m plico serve --host 0.0.0.0 --no-worker --proxy"]
