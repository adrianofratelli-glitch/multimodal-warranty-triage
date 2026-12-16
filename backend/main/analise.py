"""Rota de análise e o pipeline completo: embeddings, precedentes, veredito do LLM e gravação do chamado."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from uuid import uuid4

from bson import BSON
from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

import config
import langfuse_tracing as tracing
import observability
import rag
from db import SafeQueryError, chamados, safe_query
from defeitos_catalog import compor_frase, derivar_tipo_defeito
from guardrails_triagem import avaliar_instrucao, mascarar_pii
from llm import MODEL, analisar_veredito
from storage import upload_imagem
from voyage import MODEL as VOYAGE_MODEL

from . import consultas, entrada, nucleo

logger = logging.getLogger("mm_garantia")

@nucleo.app.post("/api/analisar")
async def analisar(
    request: Request,
    imagem: UploadFile,
    numero_pedido: str = Form(...),
    sku: str = Form(...),
    descricao: str = Form(""),
    checklist: list[str] = Form(default=[]),
    modo: str = Form("vector"),  # "vector" (padrão) ou "hybrid" ($rankFusion)
    # Fotos extras, uma por item de checklist marcado — cada uma gera seu próprio
    # embedding multimodal (roda verificar_identidade também) e vai junto da foto
    # principal para o Claude no veredito; não é só evidência guardada.
    fotos_extra: list[UploadFile] = File(default=[]),
    fotos_extra_itens: list[str] = Form(default=[]),
):
    if modo not in {"vector", "hybrid"}:
        raise HTTPException(status_code=422, detail="modo deve ser vector ou hybrid")
    if len(fotos_extra) != len(fotos_extra_itens):
        raise HTTPException(status_code=422, detail="Cada foto extra precisa estar associada a exatamente um item do checklist.")
    if len(descricao) > config.MAX_DESCRIPTION_CHARS:
        raise HTTPException(status_code=422, detail="descrição excede o limite permitido")

    produto = await consultas._resolver_produto(numero_pedido, sku)
    categoria = produto["categoria"]
    tabela = await consultas._tabela_catalogo(categoria)
    checklist, fotos_extra_itens = entrada._validar_entrada_analise(
        numero_pedido, sku, descricao, checklist, fotos_extra_itens, tabela
    )

    pil, imagem_jpeg = await entrada._ler_e_normalizar(imagem)
    media_type = "image/jpeg"
    extras_normalizadas = [await entrada._ler_e_normalizar(f) for f in fotos_extra]

    # Idempotência: hash determinístico da entrada mais estável (foto principal
    # normalizada + sku/pedido + checklist) + reserva atômica em `idempotencia`.
    request_id = request.headers.get("x-request-id") or uuid4().hex[:16]
    idempotency_hash = entrada._idempotency_hash(imagem_jpeg, numero_pedido, sku, checklist)
    existente = await entrada._buscar_chamado_idempotente(idempotency_hash)
    if not existente and not await entrada._reservar_idempotencia(idempotency_hash, request_id):
        existente = await entrada._aguardar_chamado_concorrente(idempotency_hash)
    if existente:
        logger.info(
            "idempotent replay numero_pedido=%s sku=%s numero_chamado=%s",
            numero_pedido, sku, existente["numero_chamado"],
        )
        observability.metrics.bump("analisar_idempotent_replay")
        return entrada._resposta_de_chamado_existente(existente)

    try:
        return await _processar_analise(
            request_id=request_id, numero_pedido=numero_pedido, produto=produto, categoria=categoria,
            tabela=tabela, checklist=checklist, descricao=descricao, modo=modo, pil=pil,
            imagem_jpeg=imagem_jpeg, media_type=media_type, extras_normalizadas=extras_normalizadas,
            fotos_extra_itens=fotos_extra_itens, idempotency_hash=idempotency_hash,
        )
    finally:
        # Sucesso: o próprio chamado (janela de 60 s) passa a responder aos replays.
        # Falha: o próximo envio idêntico pode tentar de novo na hora.
        await entrada._liberar_idempotencia(idempotency_hash, request_id)


async def _processar_analise(
    *, request_id, numero_pedido, produto, categoria, tabela, checklist, descricao, modo, pil,
    imagem_jpeg, media_type, extras_normalizadas, fotos_extra_itens, idempotency_hash,
):
    chamado = {
        "categoria": categoria,
        "produto": {"sku": produto["sku"], "nome": produto["nome"]},
        "checklist": checklist,
        "descricao_cliente": descricao,
    }
    frase = compor_frase(chamado)
    # PII sai antes de qualquer coisa que deixe o processo além do banco: prompt do
    # Claude, trace do Langfuse e logs. O relato original fica só no documento.
    frase_mascarada = mascarar_pii(frase)
    alerta_texto = avaliar_instrucao(descricao)
    if alerta_texto["suspeito"]:
        observability.metrics.bump("relato_instrucao_suspeita")
        logger.warning("relato com possível instrução embutida request_id=%s motivo=%s", request_id, alerta_texto["motivo"])
    trace = tracing.start_trace(
        name="triagem_garantia",
        input_text=frase_mascarada,
        session_id=request_id,
        metadata={"categoria": categoria, "sku": produto["sku"], "modo": modo,
                  "fotos_extra": len(extras_normalizadas), "alerta_relato": alerta_texto["suspeito"]},
    )

    numero_chamado = entrada._gerar_numero_chamado()
    key = f"chamados/{numero_chamado}/foto.jpg"
    # Upload em task paralela: não bloqueia o caminho crítico (embedding → RAG →
    # veredito); o resultado só é aguardado na montagem da resposta.
    upload_task = asyncio.create_task(
        run_in_threadpool(upload_imagem, imagem_jpeg, key, media_type)
    )
    extras_upload_tasks = [
        asyncio.create_task(
            run_in_threadpool(
                upload_imagem, jpeg_bytes, f"chamados/{numero_chamado}/extra_{i}_{item}.jpg", media_type
            )
        )
        for i, ((_, jpeg_bytes), item) in enumerate(zip(extras_normalizadas, fotos_extra_itens, strict=True))
    ]
    todas_uploads = [upload_task, *extras_upload_tasks]

    t_embed = time.perf_counter()
    try:
        # Precedentes usam frase + foto; a identidade usa só a foto (rag.py explica
        # o viés do nome do produto). Os dois embeddings saem em paralelo.
        query_vector, ident_vector = await asyncio.gather(entrada._embed(frase, pil), entrada._embed_imagem(pil))
        # Foto extra: identidade só-imagem também. O vetor frase + foto extra não é
        # usado em nenhuma busca, então não é calculado.
        extras_vetores = await asyncio.gather(*(entrada._embed_imagem(extra_pil) for extra_pil, _ in extras_normalizadas))
    except nucleo.PROVIDER_TRANSIENT_ERRORS as e:
        entrada._cancelar(todas_uploads)
        logger.warning("multimodal embedding failed (%s) request_id=%s: %s", type(e).__name__, request_id, str(e)[:200])
        tracing.finish_trace(trace, output={"erro": "embedding", "tipo": type(e).__name__})
        raise SafeQueryError(
            "embedding", "A Voyage não respondeu a tempo depois de novas tentativas. Tente de novo em instantes."
        ) from e
    except Exception as e:
        entrada._cancelar(todas_uploads)
        logger.critical("Unexpected error in multimodal embedding — programming bug suspected request_id=%s", request_id, exc_info=True)
        tracing.finish_trace(trace, output={"erro": "embedding_interno"})
        raise SafeQueryError("embedding", "Falha inesperada ao gerar o embedding multimodal.") from e
    tracing.log_span(trace, name="voyage_embedding", output_data={"dim": len(query_vector), "vetores": 2 + len(extras_vetores)},
                     metadata={"model": VOYAGE_MODEL, "latency_ms": int((time.perf_counter() - t_embed) * 1000)})

    # Identidade e precedentes são consultas independentes sobre o mesmo vetor.
    # Identidade roda pra foto principal E pra cada foto extra — o mais restritivo
    # vence (se qualquer foto divergir do SKU, o chamado inteiro fica sinalizado).
    # $rerank recebe a frase com PII mascarada: o texto sai do cluster para a Voyage.
    if modo == "hybrid":
        busca = rag.hybrid_search(query_vector, frase, categoria, texto_rerank=frase_mascarada)
    else:
        busca = rag.vector_search(query_vector, categoria, texto_rerank=frase_mascarada)
    t_busca = time.perf_counter()
    try:
        identidade_principal, *identidades_extra, (precedentes, funnel) = await asyncio.gather(
            rag.verificar_identidade(ident_vector, produto["sku"], categoria),
            *(rag.verificar_identidade(v, produto["sku"], categoria) for v in extras_vetores),
            busca,
        )
    except BaseException:
        entrada._cancelar(todas_uploads)
        tracing.finish_trace(trace, output={"erro": "busca"})
        raise
    funnel["latency_ms"] = int((time.perf_counter() - t_busca) * 1000)
    identidade = {
        **identidade_principal,
        "fotos_extra": [
            {"item": item, **ident}
            for item, ident in zip(fotos_extra_itens, identidades_extra, strict=True)
        ],
    }
    # O status mais severo entre a foto principal e as extras vale para o chamado.
    combinado = rag.combinar_identidades([identidade_principal, *identidades_extra])
    identidade.update(status_chamado=combinado["status"], motivo_chamado=combinado["motivo"],
                      abaixo_threshold=combinado["status"] != "aprovado")
    tracing.log_span(trace, name="atlas_vector_search",
                     output_data={"precedentes": len(precedentes), "identidade_score": identidade.get("score"),
                                  "identidade_abaixo_threshold": identidade["abaixo_threshold"],
                                  "identidade_status": identidade["status_chamado"]},
                     metadata={"modo": funnel.get("modo"), "latency_ms": funnel["latency_ms"],
                               "rerank": funnel.get("rerank")})

    imagens_extra_veredito = [
        (jpeg_bytes, media_type, item)
        for (_, jpeg_bytes), item in zip(extras_normalizadas, fotos_extra_itens, strict=True)
    ]
    # analisar_veredito nunca lança por falha do provedor: devolve o fallback de
    # revisão manual. Exceção aqui é bug e sobe como 500 (com a trava liberada).
    veredito = await analisar_veredito(
        imagem_jpeg, media_type, frase_mascarada, precedentes, imagens_extra_veredito, alerta_texto=alerta_texto
    )
    meta = veredito.get("_meta", {})
    tracing.log_generation(
        trace, name="claude_veredito", model=meta.get("model", MODEL), input_text=frase_mascarada,
        output={k: v for k, v in veredito.items() if k != "_meta"},
        usage={"input": meta.get("input_tokens", 0), "output": meta.get("output_tokens", 0), "unit": "TOKENS"}
        if "input_tokens" in meta else None,
        metadata={"mode": meta.get("mode"), "latency_ms": meta.get("latency_ms"), "gateway": "grove"},
    )

    # Achado #2 — a chamada cara ao Claude (paga) já aconteceu nesse ponto.
    # Persistimos o veredito AGORA, num estado intermediário sem depender do
    # upload de imagem terminar. Se o upload falhar depois (disco cheio,
    # storage lento, qualquer transitório) o veredito não se perde — o doc já
    # está gravado e pode ser reconciliado/retomado manualmente depois.
    doc = {
        "numero_chamado": numero_chamado,
        "numero_pedido": numero_pedido.strip().upper(),
        "produto": chamado["produto"],
        "categoria": categoria,
        "tipo_defeito": derivar_tipo_defeito(tabela, checklist),
        "checklist": checklist,
        "descricao_cliente": descricao,
        "frase_analise": frase,
        "imagem_cliente_uri": None,
        "fotos_extra": [],
        "embedding": query_vector,
        "veredito": veredito,
        "identidade_produto": identidade,
        "resolucao_final": None,
        "status": "veredito_pronto_aguardando_upload",
        "idempotency_hash": idempotency_hash,
        "created_at": datetime.now(UTC),
    }
    t_insert = time.perf_counter()
    numero_chamado = await entrada._inserir_chamado_com_retry(doc)
    insert_ms = (time.perf_counter() - t_insert) * 1000

    try:
        uri, imagem_url = await upload_task
        extras_uploads = await asyncio.gather(*extras_upload_tasks)
    except Exception as e:
        # O veredito (já pago) está seguro em `doc` acima — só a foto não
        # terminou de subir. status fica "veredito_pronto_aguardando_upload"
        # em vez de se perder; o chamado pode ser reconciliado depois.
        logger.exception("image upload failed after verdict was persisted numero_chamado=%s", numero_chamado)
        tracing.finish_trace(trace, output={"erro": "upload", "numero_chamado": numero_chamado})
        raise SafeQueryError(
            "imagem",
            f"Veredito obtido e preservado (chamado {numero_chamado}), mas falhou ao salvar a imagem. Tente reenviar a foto.",
        ) from e

    fotos_extra_doc = [
        {"item": item, "uri": extra_uri, "url": extra_url}
        for item, (extra_uri, extra_url) in zip(fotos_extra_itens, extras_uploads, strict=True)
    ]

    # Evidência medida da tese "um documento por chamado": tudo que a triagem
    # produziu (metadados, vetor, identidade, veredito, referência da foto) vive num
    # único documento, gravado com 1 insert + 1 update atômicos (cada um), sem
    # transação entre coleções. Os números vão para a UI e para o doc.
    persistencia = {
        "documentos": 1,
        "escritas": 2,
        "colecoes": 1,
        "documento_bytes": len(BSON.encode({k: v for k, v in doc.items() if k != "_id"})),
        "embedding_floats": len(query_vector),
        "insert_ms": round(insert_ms, 1),
    }
    t_update = time.perf_counter()
    # Reconciliação: agora que o upload terminou, promove o chamado pro estado
    # final normal (mesmo contrato de sempre — status "em_analise").
    await safe_query(
        chamados().update_one(
            {"numero_chamado": numero_chamado},
            {"$set": {
                "imagem_cliente_uri": uri,
                "fotos_extra": fotos_extra_doc,
                "status": "em_analise",
                "persistencia": persistencia,
            }},
        )
    )
    persistencia["update_ms"] = round((time.perf_counter() - t_update) * 1000, 1)

    tracing.finish_trace(trace, output={"numero_chamado": numero_chamado, "classificacao": veredito["classificacao"],
                                        "confianca": veredito["confianca"], "alerta_manipulacao": veredito["alerta_manipulacao"]})

    return nucleo.clean({
        "numero_chamado": numero_chamado,
        "categoria": categoria,
        "produto": chamado["produto"],
        "frase_analise": frase,
        "imagem_url": imagem_url,
        "fotos_extra": fotos_extra_doc,
        "veredito": veredito,
        "identidade": identidade,
        "precedentes": [{k: v for k, v in p.items() if k != "embedding"} for p in precedentes],
        "funnel": funnel,
        "embedding_model": VOYAGE_MODEL,
        "embedding_dim": len(query_vector),
        "persistencia": persistencia,
    })
