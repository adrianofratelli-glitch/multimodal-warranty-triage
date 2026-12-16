"""Leitura e normalização da imagem, validação da entrada, idempotência (reserva, espera, liberação), número do chamado e embeddings."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError

import config
from db import SafeQueryError, chamados, db, safe_query
from storage import url_for
from voyage import EMBED_DIM, embed_imagem, embed_multimodal
from voyage import MODEL as VOYAGE_MODEL

from . import nucleo

logger = logging.getLogger("mm_garantia")

async def _ler_e_normalizar(upload: UploadFile) -> tuple[Image.Image, bytes]:
    """Valida, lê e normaliza um UploadFile para JPEG (mesmo contrato da foto principal).

    O nome do arquivo enviado nunca é usado (a chave de storage é gerada aqui), o
    content-type só é um primeiro filtro: quem decide é o formato real dos bytes.
    """
    if upload.content_type not in nucleo.ALLOWED_MEDIA:
        raise SafeQueryError("imagem", f"Formato '{upload.content_type}' não aceito. Envie JPEG ou PNG.")
    imagem_bytes = await upload.read(config.MAX_IMAGE_BYTES + 1)
    if not imagem_bytes:
        raise SafeQueryError("imagem", "Nenhuma imagem recebida.")
    if len(imagem_bytes) > config.MAX_IMAGE_BYTES:
        mb = config.MAX_IMAGE_BYTES // (1024 * 1024)
        raise SafeQueryError("imagem_grande", f"Imagem maior que o limite de {mb} MB.")
    try:
        source = Image.open(io.BytesIO(imagem_bytes))
        if source.format not in nucleo.ALLOWED_FORMATS:
            raise SafeQueryError(
                "imagem", f"O conteúdo do arquivo é {source.format or 'desconhecido'}, não JPEG/PNG. Envie uma foto JPEG ou PNG."
            )
        if source.width * source.height > config.MAX_IMAGE_PIXELS:
            raise SafeQueryError(
                "imagem",
                f"Imagem excede o limite de {config.MAX_IMAGE_PIXELS:,} pixels.",
            )
        # Aplica a orientação do EXIF antes de descartá-lo: a foto de celular chega
        # "em pé" e nenhum metadado (GPS, aparelho, EXIF malformado) segue adiante.
        pil = ImageOps.exif_transpose(source).convert("RGB")
    except SafeQueryError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise SafeQueryError("imagem", "Arquivo enviado não é uma imagem válida ou está corrompido.") from e
    # Normaliza TUDO para JPEG: garante que o media_type bate com os bytes e que o
    # formato é sempre suportado pelo Claude (evita 400 com PNG/WebP/content-type
    # divergente). A mesma imagem normalizada vai pro storage, Voyage e Claude.
    # Thumbnail 1568x1568 primeiro: é o teto que a visão do Claude usa — acima
    # disso a API redimensiona do lado dela cobrando os tokens da imagem cheia.
    pil.thumbnail((1568, 1568))
    _buf = io.BytesIO()
    pil.save(_buf, format="JPEG", quality=90)  # sem exif=: o JPEG sai sem metadados
    return pil, _buf.getvalue()


def _validar_entrada_analise(
    numero_pedido: str,
    sku: str,
    descricao: str,
    checklist: list[str],
    fotos_extra_itens: list[str],
    tabela: dict[str, str],
) -> tuple[list[str], list[str]]:
    if not numero_pedido.strip() or len(numero_pedido) > 80:
        raise HTTPException(status_code=422, detail="numero_pedido inválido")
    if not sku.strip() or len(sku) > 120:
        raise HTTPException(status_code=422, detail="sku inválido")
    if len(descricao) > config.MAX_DESCRIPTION_CHARS:
        raise HTTPException(status_code=422, detail="descrição excede o limite permitido")
    if len(fotos_extra_itens) > config.MAX_EXTRA_IMAGES:
        raise HTTPException(status_code=422, detail="quantidade de fotos extras excede o limite")

    normalized_checklist = [item.strip() for item in checklist]
    normalized_extra_items = [item.strip() for item in fotos_extra_itens]
    if len(normalized_checklist) != len(set(normalized_checklist)):
        raise HTTPException(status_code=422, detail="checklist contém itens duplicados")
    unknown = set(normalized_checklist) - set(tabela)
    if unknown:
        raise HTTPException(status_code=422, detail="checklist contém item desconhecido")
    if not set(normalized_extra_items).issubset(normalized_checklist):
        raise HTTPException(status_code=422, detail="foto extra deve referenciar um item marcado")
    return normalized_checklist, normalized_extra_items


def _idempotency_hash(imagem_jpeg: bytes, numero_pedido: str, sku: str, checklist: list[str]) -> str:
    """Hash determinístico dos dados de entrada mais estáveis do pedido de análise.

    Calculado no BACKEND (não depende do frontend mandar uma chave) a partir do
    conteúdo binário já normalizado da foto principal + sku/pedido + checklist
    serializado de forma estável (ordenado — checklist já vem sem duplicatas).
    Não inclui fotos extras/descrição: são o "resto" do payload, e um duplo-clique
    ou retry de rede reenvia byte-a-byte o mesmo multipart.
    """
    h = hashlib.sha256()
    h.update(imagem_jpeg)
    h.update(b"|")
    h.update(numero_pedido.strip().upper().encode())
    h.update(b"|")
    h.update(sku.encode())
    h.update(b"|")
    h.update(json.dumps(sorted(checklist)).encode())
    return h.hexdigest()


def _gerar_numero_chamado() -> str:
    return f"CHM-{datetime.now(UTC).year}-{uuid4().hex[:6].upper()}"


async def _inserir_chamado_com_retry(doc: dict, max_tentativas: int = 3) -> str:
    """Insere `doc` em chamados(); em colisão de numero_chamado (achado #7 — 6
    hex chars tem chance baixa mas não nula de colidir), gera outro numero e
    tenta de novo, sem reprocessar o veredito (já está em memória em doc).
    """
    for tentativa in range(max_tentativas):
        try:
            await safe_query(chamados().insert_one(doc))
            return doc["numero_chamado"]
        except SafeQueryError as e:
            if e.kind == "duplicado" and tentativa < max_tentativas - 1:
                logger.warning(
                    "numero_chamado colidiu (tentativa %s/%s), gerando outro", tentativa + 1, max_tentativas
                )
                doc.pop("_id", None)
                doc["numero_chamado"] = _gerar_numero_chamado()
                continue
            raise
    raise SafeQueryError("duplicado", "Não foi possível gerar um numero_chamado único.")


async def _buscar_chamado_idempotente(idempotency_hash: str) -> dict | None:
    limiar = datetime.now(UTC) - timedelta(seconds=nucleo.IDEMPOTENCY_WINDOW_SECONDS)
    return await safe_query(
        chamados().find_one(
            {"idempotency_hash": idempotency_hash, "created_at": {"$gte": limiar}},
            {"embedding": 0},
            sort=[("created_at", -1)],
            max_time_ms=config.MAX_TIME_MS,
        )
    )


def _idempotencia():
    return db()[nucleo.IDEMPOTENCIA_COLL]


async def _reservar_idempotencia(idempotency_hash: str, request_id: str) -> bool:
    """Reserva atômica do hash: `_id` único em `idempotencia` funciona como trava.

    Sem isso, dois envios idênticos simultâneos (duplo clique, duas abas, retry de
    rede) passavam juntos pelo find_one acima e os dois pagavam embedding + LLM e
    gravavam dois chamados. Com a trava, só o primeiro processa; o segundo espera
    o chamado aparecer e devolve o mesmo. Uma reserva mais velha que a janela
    (processo que morreu no meio) pode ser retomada. TTL em `expires_at` limpa o resto.
    """
    agora = datetime.now(UTC)
    doc = {
        "_id": idempotency_hash,
        "created_at": agora,
        "expires_at": agora + timedelta(seconds=nucleo.IDEMPOTENCY_WAIT_SECONDS + nucleo.IDEMPOTENCY_WINDOW_SECONDS),
        "request_id": request_id,
    }
    try:
        await safe_query(_idempotencia().insert_one(doc))
        return True
    except SafeQueryError as e:
        if e.kind != "duplicado":
            raise
    vencida = agora - timedelta(seconds=nucleo.IDEMPOTENCY_WAIT_SECONDS)
    res = await safe_query(
        _idempotencia().update_one(
            {"_id": idempotency_hash, "created_at": {"$lt": vencida}},
            {"$set": {"created_at": agora, "expires_at": doc["expires_at"], "request_id": request_id}},
        )
    )
    return res.modified_count == 1


async def _liberar_idempotencia(idempotency_hash: str, request_id: str) -> None:
    """Libera a trava ao fim do processamento (com sucesso ou não)."""
    try:
        await safe_query(_idempotencia().delete_one({"_id": idempotency_hash, "request_id": request_id}))
    except SafeQueryError:
        logger.warning("não foi possível liberar a reserva de idempotência (expira pelo TTL)")


async def _aguardar_chamado_concorrente(idempotency_hash: str) -> dict:
    prazo = time.monotonic() + nucleo.IDEMPOTENCY_WAIT_SECONDS
    while time.monotonic() < prazo:
        existente = await _buscar_chamado_idempotente(idempotency_hash)
        if existente:
            return existente
        reserva = await safe_query(_idempotencia().find_one({"_id": idempotency_hash}, {"_id": 1}))
        if reserva is None:
            # Trava liberada: ou o primeiro envio terminou (o chamado já existe) ou falhou.
            existente = await _buscar_chamado_idempotente(idempotency_hash)
            if existente:
                return existente
            break
        await asyncio.sleep(0.5)
    raise SafeQueryError(
        "em_processamento",
        "Um envio idêntico deste chamado ainda está em processamento ou falhou. Aguarde alguns segundos e tente de novo.",
    )


def _resposta_de_chamado_existente(doc: dict) -> dict:
    """Reconstrói o payload de resposta de /api/analisar a partir de um chamado
    já persistido (replay idempotente — achado #1 — ou o próprio doc recém-criado).
    """
    imagem_url = url_for(doc["imagem_cliente_uri"]) if doc.get("imagem_cliente_uri") else None
    return nucleo.clean({
        "numero_chamado": doc["numero_chamado"],
        "categoria": doc["categoria"],
        "produto": doc["produto"],
        "frase_analise": doc["frase_analise"],
        "imagem_url": imagem_url,
        "fotos_extra": doc.get("fotos_extra", []),
        "veredito": doc["veredito"],
        "identidade": doc.get("identidade_produto"),
        "precedentes": [],
        "funnel": {"modo": "idempotent_replay"},
        "embedding_model": VOYAGE_MODEL,
        "embedding_dim": len(doc["embedding"]) if doc.get("embedding") else EMBED_DIM,
        "persistencia": doc.get("persistencia"),
        "idempotent_replay": True,
    })


def _cancelar(tasks: list) -> None:
    for t in tasks:
        t.cancel()


async def _embed(frase: str, pil: Image.Image) -> list[float]:
    return await asyncio.wait_for(
        run_in_threadpool(embed_multimodal, frase, pil, "query"), timeout=nucleo.EMBED_DEADLINE_SECONDS
    )


async def _embed_imagem(pil: Image.Image) -> list[float]:
    """Vetor só da imagem para a identidade (a frase nomeia o SKU e enviesaria o score)."""
    return await asyncio.wait_for(
        run_in_threadpool(embed_imagem, pil, "query"), timeout=nucleo.EMBED_DEADLINE_SECONDS
    )
