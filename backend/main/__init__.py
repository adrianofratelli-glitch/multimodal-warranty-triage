"""FastAPI — Análise de Garantia Multimodal.

Fluxo do portal: pedido -> produto -> checklist+descrição -> foto -> análise.
Caminho B: embedding multimodal MANUAL, imagem em storage local (file://),
$vectorSearch com queryVector pré-computado + filtro {categoria, status:resolvido},
veredito do Claude via tool use (sempre revisao_humana=true).

MongoDB como motor: pedidos, catálogo e chamados são collections; lookup e
checklist LEEM do banco (não mais de dicts hardcoded). Erros -> SafeQueryError -> Banner.
"""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI). Não ordene.
# isort: off
from . import nucleo  # noqa: F401
from . import consultas  # noqa: F401
from . import entrada  # noqa: F401
from . import analise  # noqa: F401
from . import revisao  # noqa: F401
# isort: on

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('ALLOWED_FORMATS', 'ALLOWED_MEDIA', 'EMBED_DEADLINE_SECONDS', 'IDEMPOTENCIA_COLL', 'IDEMPOTENCY_WAIT_SECONDS', 'IDEMPOTENCY_WINDOW_SECONDS', 'PROVIDER_TRANSIENT_ERRORS', '_STATUS_POR_KIND', '_request_observability', 'api_metrics', 'app', 'clean', 'prometheus_metrics', 'safe_query_handler'), 'nucleo'),
    **dict.fromkeys(('LookupBody', '_counts_por_status', '_resolver_produto', '_tabela_catalogo', 'checklist', 'health', 'listar_pedidos', 'liveness', 'lookup'), 'consultas'),
    **dict.fromkeys(('_aguardar_chamado_concorrente', '_buscar_chamado_idempotente', '_cancelar', '_embed', '_embed_imagem', '_gerar_numero_chamado', '_idempotencia', '_idempotency_hash', '_inserir_chamado_com_retry', '_ler_e_normalizar', '_liberar_idempotencia', '_reservar_idempotencia', '_resposta_de_chamado_existente', '_validar_entrada_analise'), 'entrada'),
    **dict.fromkeys(('_processar_analise', 'analisar'), 'analise'),
    **dict.fromkeys(('RevisarBody', 'analytics', 'chamados_pendentes', 'chamados_stream', 'revisar'), 'revisao'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'BSON': ('analise',),
    'BaseModel': ('consultas', 'revisao'),
    'CORSMiddleware': ('nucleo',),
    'EMBED_DIM': ('consultas', 'entrada'),
    'FastAPI': ('nucleo',),
    'Field': ('consultas', 'revisao'),
    'File': ('analise',),
    'Form': ('analise',),
    'HTTPException': ('analise', 'entrada', 'revisao'),
    'Image': ('entrada', 'nucleo'),
    'ImageOps': ('entrada',),
    'InvalidId': ('revisao',),
    'JSONResponse': ('nucleo',),
    'MODEL': ('analise', 'consultas'),
    'ObjectId': ('nucleo', 'revisao'),
    'Request': ('analise', 'nucleo'),
    'Response': ('nucleo',),
    'SafeQueryError': ('analise', 'consultas', 'entrada', 'nucleo'),
    'StaticFiles': ('nucleo',),
    'StreamingResponse': ('revisao',),
    'UTC': ('analise', 'entrada', 'revisao'),
    'UnidentifiedImageError': ('entrada',),
    'UploadFile': ('analise', 'entrada'),
    'VOYAGE_MODEL': ('analise', 'consultas', 'entrada'),
    'analisar_veredito': ('analise',),
    'anthropic': ('nucleo',),
    'asyncio': ('analise', 'entrada'),
    'avaliar_instrucao': ('analise',),
    'catalogo': ('consultas',),
    'chamados': ('analise', 'consultas', 'entrada', 'revisao'),
    'compor_frase': ('analise',),
    'config': ('analise', 'consultas', 'entrada', 'nucleo', 'revisao'),
    'datetime': ('analise', 'entrada', 'nucleo', 'revisao'),
    'db': ('entrada',),
    'derivar_tipo_defeito': ('analise',),
    'embed_imagem': ('entrada',),
    'embed_multimodal': ('entrada',),
    'get_client': ('consultas',),
    'hashlib': ('entrada',),
    'io': ('entrada',),
    'json': ('entrada', 'revisao'),
    'logging': ('analise', 'entrada', 'nucleo', 'revisao'),
    'mascarar_pii': ('analise',),
    'observability': ('analise', 'nucleo'),
    'os': ('nucleo',),
    'pedidos': ('consultas',),
    'rag': ('analise',),
    'run_in_threadpool': ('analise', 'entrada'),
    'safe_query': ('analise', 'consultas', 'entrada', 'revisao'),
    'time': ('analise', 'entrada', 'nucleo'),
    'timedelta': ('entrada',),
    'tracing': ('analise',),
    'upload_imagem': ('analise',),
    'url_for': ('entrada',),
    'uuid4': ('analise', 'entrada', 'nucleo'),
    'voyageai_error': ('nucleo',),
}

class _Pacote(types.ModuleType):
    def __getattr__(self, nome):
        modulo = _DONO.get(nome) or (_IMPORTADOS.get(nome) or (None,))[0]
        if modulo is None:
            raise AttributeError(f"module {__name__!r} has no attribute {nome!r}")
        # the package's own submodule, not sys.modules: a re-import elsewhere must not cross the wires
        return getattr(self.__dict__[modulo], nome)

    def __setattr__(self, nome, valor):
        if nome in _DONO:
            raise AttributeError(
                f"{nome!r} mora em {__name__}.{_DONO[nome]}: troque lá, senão quem chama não vê a troca"
            )
        if nome in _IMPORTADOS:
            raise AttributeError(
                f"{nome!r} é importado por {', '.join(f'{__name__}.{m}' for m in _IMPORTADOS[nome])}: troque em cada um"
            )
        super().__setattr__(nome, valor)


sys.modules[__name__].__class__ = _Pacote
