# Image de production de Plico : l'application web ou le worker (même image, autre commande).
FROM python:3.13-slim

# OCR des pages scannées : Tesseract avec la langue française.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-fra \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1

# Jamais en administrateur (root) : un utilisateur dédié, propriétaire des seuls PDF.
RUN useradd --create-home --uid 10001 plico \
    && mkdir -p /app/data/pdfs \
    && chown -R plico /app/data
USER plico

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

# Application web derrière Caddy ; le worker est un autre conteneur (voir docker-compose.prod.yml).
CMD ["sh", "-c", "python -m plico init-db && python -m plico serve --host 0.0.0.0 --no-worker --proxy"]
