# Cloud Run image: FastAPI BFF + in-process worker + local OCR, sized for a 1 GB instance.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Tesseract OCR engine + English model (~30 MB). No GPU, no local LLM.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY guidelines ./guidelines
COPY policies ./policies
COPY prompts ./prompts
COPY data ./data
COPY samples ./samples

RUN useradd --uid 10001 --create-home appuser
USER appuser

# One gunicorn worker: the in-process queue and the file store need a single process.
# PORT is set by Cloud Run (8080 by default).
CMD exec gunicorn app.bff.main:app \
    --worker-class uvicorn_worker.UvicornWorker \
    --workers 1 \
    --bind 0.0.0.0:${PORT:-8080} \
    --timeout 120 \
    --graceful-timeout 25 \
    --access-logfile -
