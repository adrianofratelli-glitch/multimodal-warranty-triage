"""Fila de chamados pendentes, revisão humana, analytics e stream de chamados."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import config
from db import chamados, safe_query

from . import consultas, nucleo

logger = logging.getLogger("mm_garantia")

@nucleo.app.get("/api/chamados/pendentes")
async def chamados_pendentes(before_created_at: str | None = None, before_id: str | None = None, limit: int = 50):
    """Fila de revisão, paginada por cursor (achado #3).

    `cursor.to_list(length=50)` sem skip/cursor real deixava os casos mais
    antigos (ordenados created_at desc) permanentemente invisíveis acima de 50
    pendentes. Paginação real por (created_at, _id) — chave estável mesmo com
    created_at empatado — via `before_created_at`/`before_id` (do próximo_cursor
    da página anterior). Sem esses params, retorna a primeira página.
    """
    limit = max(1, min(limit, 100))
    query: dict = {"status": "em_analise"}
    if before_created_at:
        try:
            marco = datetime.fromisoformat(before_created_at)
        except ValueError as e:
            raise HTTPException(status_code=422, detail="before_created_at inválido (use ISO 8601)") from e
        if before_id:
            try:
                marco_id = ObjectId(before_id)
            except InvalidId as e:
                raise HTTPException(status_code=422, detail="before_id inválido") from e
            query["$or"] = [
                {"created_at": {"$lt": marco}},
                {"created_at": marco, "_id": {"$lt": marco_id}},
            ]
        else:
            query["created_at"] = {"$lt": marco}

    cursor = (
        chamados()
        .find(query, {"embedding": 0}, max_time_ms=config.MAX_TIME_MS)
        .sort([("created_at", -1), ("_id", -1)])
    )
    docs = await safe_query(cursor.to_list(length=limit + 1))
    has_more = len(docs) > limit
    docs = docs[:limit]

    next_cursor = None
    if has_more and docs:
        ultimo = docs[-1]
        next_cursor = {"created_at": ultimo["created_at"].isoformat(), "id": str(ultimo["_id"])}

    total_pendentes = (await consultas._counts_por_status(chamados())).get("em_analise", 0)

    return nucleo.clean({
        "chamados": docs,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "total_pendentes": total_pendentes,
    })


class RevisarBody(BaseModel):
    numero_chamado: str = Field(..., min_length=1, max_length=80)
    resolucao_final: str = Field(..., min_length=1, max_length=2000)
    reviewer: str = Field("demo-user", min_length=1, max_length=120)


@nucleo.app.post("/api/revisar")
async def revisar(body: RevisarBody):
    res = await safe_query(
        chamados().update_one(
            {"numero_chamado": body.numero_chamado, "status": "em_analise"},
            {"$set": {
                "resolucao_final": body.resolucao_final,
                "status": "resolvido",
                "veredito.revisao_humana": True,
                "reviewer": body.reviewer,
                "revisado_at": datetime.now(UTC),
            }},
        )
    )
    if res.matched_count == 0:
        existing = await safe_query(
            chamados().find_one(
                {"numero_chamado": body.numero_chamado},
                {"_id": 1, "status": 1},
                max_time_ms=config.MAX_TIME_MS,
            )
        )
        if existing:
            raise HTTPException(status_code=409, detail="Chamado já foi revisado.")
        raise HTTPException(status_code=404, detail=f"Chamado {body.numero_chamado} não encontrado.")
    doc = await safe_query(
        chamados().find_one({"numero_chamado": body.numero_chamado}, {"embedding": 0}, max_time_ms=config.MAX_TIME_MS)
    )
    return nucleo.clean(doc)


@nucleo.app.get("/api/analytics")
async def analytics():
    """Aggregation Pipeline — material para Atlas Charts: distribuição de
    classificações, confiança média e latência média do modelo, por categoria."""
    col = chamados()
    por_classificacao = await safe_query(col.aggregate([
        {"$group": {
            "_id": "$veredito.classificacao",
            "n": {"$sum": 1},
            "confianca_media": {"$avg": "$veredito.confianca"},
            "latencia_media_ms": {"$avg": "$veredito._meta.latency_ms"},
        }},
        {"$sort": {"n": -1}},
    ], maxTimeMS=config.MAX_TIME_MS).to_list(length=20))

    por_categoria = await safe_query(col.aggregate([
        {"$group": {
            "_id": {"categoria": "$categoria", "classificacao": "$veredito.classificacao"},
            "n": {"$sum": 1},
        }},
        {"$sort": {"_id.categoria": 1, "n": -1}},
    ], maxTimeMS=config.MAX_TIME_MS).to_list(length=100))

    return nucleo.clean({"por_classificacao": por_classificacao, "por_categoria": por_categoria})


@nucleo.app.get("/api/chamados/stream")
async def chamados_stream():
    """Change Stream (SSE) — empurra novos chamados em_analise em tempo real,
    sem polling. Demonstra real-time operacional nativo do MongoDB."""

    async def _gen():
        # $project no próprio stream: sem ele cada evento carrega o fullDocument
        # inteiro — incluindo o embedding de 1024 floats — pela rede a cada chamado.
        pipeline = [
            {"$match": {"operationType": {"$in": ["insert", "update", "replace"]}}},
            {"$project": {
                "operationType": 1,
                "fullDocument.numero_chamado": 1,
                "fullDocument.categoria": 1,
                "fullDocument.produto": 1,
                "fullDocument.status": 1,
            }},
        ]
        try:
            async with chamados().watch(pipeline, full_document="updateLookup") as stream:
                yield ": stream conectado\n\n"
                async for change in stream:
                    doc = change.get("fullDocument") or {}
                    if doc.get("status") != "em_analise":
                        continue
                    payload = {
                        "numero_chamado": doc.get("numero_chamado"),
                        "categoria": doc.get("categoria"),
                        "produto": doc.get("produto"),
                        "status": doc.get("status"),
                    }
                    yield f"data: {json.dumps(payload, default=str)}\n\n"
        except Exception as e:  # change streams exigem replica set (Atlas tem)
            logger.exception("change stream failed")
            yield f"event: error\ndata: {json.dumps({'message': f'Change Stream indisponível ({type(e).__name__}). A fila segue pelo botão Atualizar.'})}\n\n"

    return StreamingResponse(_gen(), media_type="text/event-stream")
