"""Erros transitórios dos provedores, limites de idempotência e imagem, app FastAPI, CORS, observabilidade, métricas, mídia e handler de consulta insegura."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from uuid import uuid4

import anthropic
import voyageai.error as voyageai_error
from bson import ObjectId
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image

import config
import observability
from db import SafeQueryError

logger = logging.getLogger("mm_garantia")

# Falhas esperadas de rede/API dos provedores (timeout, rate limit, 5xx) — ver
# achado #5: tratadas separadamente de bugs de programação genéricos, pra não
# misturar "provedor lento" com "TypeError no nosso código" no mesmo log/nível.
PROVIDER_TRANSIENT_ERRORS = (
    anthropic.APIError,
    voyageai_error.VoyageError,
    TimeoutError,
    ConnectionError,
    OSError,
)

# Janela de idempotência (achado #1): retries/duplo-clique dentro desse período
# reaproveitam o chamado já criado em vez de reprocessar (LLM+embedding pagos
# de novo). Curta o suficiente para não confundir com uma nova triagem legítima
# do mesmo produto minutos depois.
IDEMPOTENCY_WINDOW_SECONDS = 60
# Quanto um envio idêntico concorrente espera o primeiro terminar antes de 409.
IDEMPOTENCY_WAIT_SECONDS = float(os.getenv("IDEMPOTENCY_WAIT_SECONDS", "120"))
IDEMPOTENCIA_COLL = "idempotencia"
EMBED_DEADLINE_SECONDS = float(os.getenv("EMBED_DEADLINE_SECONDS", "60"))

# Pillow recusa (DecompressionBombError) imagens acima do nosso teto de pixels,
# antes de alocar memória para decodificar; o check abaixo dá a mensagem amigável.
Image.MAX_IMAGE_PIXELS = config.MAX_IMAGE_PIXELS
# MPO é o JPEG multi-imagem de celulares; o resto (GIF, WebP, BMP, TIFF, SVG...) é recusado
# mesmo que o content-type diga image/jpeg (MIME spoof).
ALLOWED_FORMATS = {"JPEG", "PNG", "MPO"}

observability.setup_logging()

app = FastAPI(title="Análise de Garantia Multimodal", version="1.1.1")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5190", "http://127.0.0.1:5190"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _request_observability(request: Request, call_next):
    """request_id on every response + per-route latency/error counters at /api/metrics."""
    request_id = request.headers.get("x-request-id") or uuid4().hex[:16]
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        observability.metrics.observe(request.url.path, 500, (time.perf_counter() - start) * 1000)
        logger.exception("unhandled error request_id=%s path=%s", request_id, request.url.path)
        raise
    elapsed_ms = (time.perf_counter() - start) * 1000
    observability.metrics.observe(request.url.path, response.status_code, elapsed_ms)
    response.headers["X-Request-Id"] = request_id
    return response


@app.get("/api/metrics")
async def api_metrics():
    """In-process counters: requests/errors/latency per route + business counters."""
    return observability.metrics.snapshot()


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics():
    return Response(observability.metrics.prometheus(), media_type="text/plain; version=0.0.4")

# Imagens servidas localmente (PoV). Em prod, trocar storage.py por S3 + CDN.
config.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
app.mount(config.MEDIA_URL_PREFIX, StaticFiles(directory=str(config.MEDIA_ROOT)), name="media")

ALLOWED_MEDIA = {"image/jpeg", "image/jpg", "image/png"}


# Erro de entrada é 4xx; só falha de infraestrutura (banco, provedor) é 503. O
# corpo é sempre {error: {kind, message}}, que o frontend mostra num Banner.
_STATUS_POR_KIND = {
    "imagem": 422,
    "imagem_grande": 413,
    "entrada": 422,
    "nao_encontrado": 404,
    "em_processamento": 409,
}


@app.exception_handler(SafeQueryError)
async def safe_query_handler(_: Request, exc: SafeQueryError):
    status = _STATUS_POR_KIND.get(exc.kind, 503)
    return JSONResponse(status_code=status, content={"error": {"kind": exc.kind, "message": exc.message}})


def clean(doc):
    if isinstance(doc, list):
        return [clean(d) for d in doc]
    if isinstance(doc, dict):
        return {k: clean(v) for k, v in doc.items()}
    if isinstance(doc, (ObjectId, datetime)):
        return str(doc)
    return doc
