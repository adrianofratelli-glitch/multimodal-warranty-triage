"""Saúde, liveness, pedidos, lookup do produto, checklist por categoria e leitura do catálogo."""

from __future__ import annotations

from pydantic import BaseModel, Field

import config
from db import SafeQueryError, catalogo, chamados, get_client, pedidos, safe_query
from llm import MODEL
from voyage import EMBED_DIM
from voyage import MODEL as VOYAGE_MODEL

from . import nucleo


@nucleo.app.get("/api/health")
async def health():
    await safe_query(get_client().admin.command("ping"))
    col = chamados()
    return {
        "ping": "ok",
        "model": MODEL,
        "embedding_model": VOYAGE_MODEL,
        "embedding_dim": EMBED_DIM,
        "db": config.DB_NAME,
        # Um único $group substitui três count_documents (3 scans → 1).
        "counts": await _counts_por_status(col),
    }


@nucleo.app.get("/health/live")
async def liveness():
    return {"status": "alive"}


async def _counts_por_status(col) -> dict:
    rows = await safe_query(
        col.aggregate(
            [{"$group": {"_id": "$status", "n": {"$sum": 1}}}],
            maxTimeMS=config.MAX_TIME_MS,
        ).to_list(length=20)
    )
    por_status = {r["_id"]: r["n"] for r in rows}
    return {
        "total": sum(por_status.values()),
        "resolvido": por_status.get("resolvido", 0),
        "em_analise": por_status.get("em_analise", 0),
    }


@nucleo.app.get("/api/pedidos")
async def listar_pedidos():
    cursor = pedidos().find({}, {"_id": 0}, max_time_ms=config.MAX_TIME_MS).sort("numero_pedido", 1)
    docs = await safe_query(cursor.to_list(length=200))
    return {"pedidos": docs}


class LookupBody(BaseModel):
    numero_pedido: str = Field(..., min_length=1, max_length=80)


@nucleo.app.post("/api/lookup")
async def lookup(body: LookupBody):
    numero = body.numero_pedido.strip().upper()
    doc = await safe_query(pedidos().find_one({"numero_pedido": numero}, {"_id": 0}, max_time_ms=config.MAX_TIME_MS))
    if not doc:
        disponiveis = await safe_query(
            pedidos().distinct("numero_pedido", maxTimeMS=config.MAX_TIME_MS)
        )
        raise SafeQueryError(
            "nao_encontrado",
            f"Pedido {numero} não encontrado. Tente um de: {', '.join(sorted(disponiveis)) or '(seed pendente)'}.",
        )
    return {"numero_pedido": numero, "produtos": doc["produtos"]}


@nucleo.app.get("/api/checklist/{categoria}")
async def checklist(categoria: str):
    doc = await safe_query(catalogo().find_one({"categoria": categoria}, {"_id": 0}, max_time_ms=config.MAX_TIME_MS))
    if not doc:
        raise SafeQueryError("nao_encontrado", f"Categoria '{categoria}' sem checklist no catálogo.")
    return {"categoria": categoria, "itens": doc["itens"]}


async def _resolver_produto(numero_pedido: str, sku: str) -> dict:
    doc = await safe_query(pedidos().find_one({"numero_pedido": numero_pedido.strip().upper()}, max_time_ms=config.MAX_TIME_MS))
    for p in (doc or {}).get("produtos", []):
        if p["sku"] == sku:
            return p
    raise SafeQueryError("entrada", f"SKU {sku} não pertence ao pedido {numero_pedido}.")


async def _tabela_catalogo(categoria: str) -> dict:
    doc = await safe_query(catalogo().find_one({"categoria": categoria}, {"_id": 0}, max_time_ms=config.MAX_TIME_MS))
    return {item["id"]: item["tipo"] for item in (doc or {}).get("itens", [])}
