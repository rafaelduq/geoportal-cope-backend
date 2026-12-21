"""Motor puro RBAC/ABAC fail-closed (sem dependência de FastAPI ou banco de dados)."""

import math
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from geoalchemy2.elements import WKBElement, WKTElement
from geoalchemy2.shape import to_shape
from shapely import wkt as shapely_wkt
from shapely.geometry import box, mapping

from app.core.exceptions import (
    AcessoNegadoError,
    CenaRestritaRequerLiberacaoError,
    ContaInativaOuBloqueadaError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    SegregacaoAdminError,
)
from app.models.cena_stac import ClassificacaoCena
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.schemas.cena_stac import (
    CenaCompletaOut,
    CenaRestritaDescobertaOut,
    OperacaoConteudoCena,
)

PERFIS_VALIDOS = frozenset({p.value for p in PerfilUsuario})
CLASSIFICACOES_VALIDAS = frozenset({c.value for c in ClassificacaoCena})
ESCOPOS_VALIDOS = frozenset({e.value for e in EscopoDescobertaRestrita})


def _extrair_valor_enum(valor: Any) -> str:
    if hasattr(valor, "value"):
        return str(valor.value)
    return str(valor)


def validar_conta_ativa(usuario: Any) -> None:
    """Garante fail-closed que o usuário existe, possui perfil válido e status ATIVA."""
    if usuario is None:
        raise AcessoNegadoError("Usuário ausente na validação de autorização.")

    status = _extrair_valor_enum(getattr(usuario, "status_conta", ""))
    if status != StatusConta.ATIVA.value:
        raise ContaInativaOuBloqueadaError(
            f"Acesso negado: conta com status '{status}'. Apenas contas ATIVA podem operar."
        )

    perfil = _extrair_valor_enum(getattr(usuario, "perfil", ""))
    if perfil not in PERFIS_VALIDOS:
        raise AcessoNegadoError(f"Acesso negado: perfil '{perfil}' não reconhecido pelo servidor.")


def calcular_envelope_grade_05(bbox: Sequence[float]) -> tuple[list[float], dict[str, Any]]:
    """Calcula célula regional aproximada alinhada à grade fixa de 0,5°.

    Garante sempre largura e altura mínimas de 0,5° mesmo quando a cena toca
    exatamente uma linha da grade, impedindo inferência da localização exata.
    """
    if len(bbox) != 4:
        raise RequisicaoInvalidaError("bbox inválido: esperado exatamente 4 coordenadas.")

    min_lon, min_lat, max_lon, max_lat = (float(c) for c in bbox)
    if not all(math.isfinite(c) for c in (min_lon, min_lat, max_lon, max_lat)):
        raise RequisicaoInvalidaError("bbox inválido: coordenadas não finitas.")
    if min_lon > max_lon or min_lat > max_lat:
        raise RequisicaoInvalidaError("bbox inválido: mínimos maiores que máximos.")
    if min_lon < -180.0 or max_lon > 180.0 or min_lat < -90.0 or max_lat > 90.0:
        raise RequisicaoInvalidaError("bbox inválido: coordenadas fora dos limites WGS84.")

    min_lon_05 = max(-180.0, math.floor(min_lon * 2.0) / 2.0)
    min_lat_05 = max(-90.0, math.floor(min_lat * 2.0) / 2.0)
    max_lon_05 = min(180.0, math.ceil(max_lon * 2.0) / 2.0)
    max_lat_05 = min(90.0, math.ceil(max_lat * 2.0) / 2.0)

    if max_lon_05 <= min_lon_05:
        if min_lon_05 + 0.5 <= 180.0:
            max_lon_05 = min_lon_05 + 0.5
        else:
            min_lon_05 = max_lon_05 - 0.5

    if max_lat_05 <= min_lat_05:
        if min_lat_05 + 0.5 <= 90.0:
            max_lat_05 = min_lat_05 + 0.5
        else:
            min_lat_05 = max_lat_05 - 0.5

    bbox_05 = [min_lon_05, min_lat_05, max_lon_05, max_lat_05]
    geojson_05 = mapping(box(min_lon_05, min_lat_05, max_lon_05, max_lat_05))
    return bbox_05, geojson_05


def extrair_geojson_geometria(geometria: Any, bbox_fallback: Sequence[float]) -> dict[str, Any]:
    """Converte geometria GeoAlchemy2, Shapely, WKT ou dict em GeoJSON Polygon."""
    if geometria is None:
        return mapping(box(*[float(c) for c in bbox_fallback]))
    if isinstance(geometria, dict):
        return geometria
    if isinstance(geometria, (WKBElement, WKTElement)):
        return mapping(to_shape(geometria))
    if isinstance(geometria, str):
        return mapping(shapely_wkt.loads(geometria))
    if hasattr(geometria, "__geo_interface__"):
        return dict(geometria.__geo_interface__)
    return mapping(box(*[float(c) for c in bbox_fallback]))


def _id_esta_autorizado_para_solicitante(usuario: Any, cena_id: UUID) -> bool:
    autorizadas = getattr(usuario, "cenas_restritas_autorizadas_ids", None) or ()
    return cena_id in {UUID(str(item)) for item in autorizadas}


def _construir_projecao_completa(
    cena: Any,
    *,
    sistema_codigo: str,
    tipo_sensor: str,
) -> CenaCompletaOut:
    bbox_real = [float(c) for c in cena.bbox]
    geometria_geojson = extrair_geojson_geometria(getattr(cena, "geometria", None), bbox_real)
    return CenaCompletaOut(
        id=cena.id,
        stac_id=cena.stac_id,
        sistema_espacial_id=cena.sistema_espacial_id,
        sistema_espacial_codigo=sistema_codigo,
        tipo_sensor=tipo_sensor,
        data_aquisicao=cena.data_aquisicao,
        classificacao=ClassificacaoCena(_extrair_valor_enum(cena.classificacao)),
        bbox=bbox_real,
        geometria=geometria_geojson,
        polarizacoes_disponiveis=list(cena.polarizacoes_disponiveis or []),
        tamanho_estimado_mb=cena.tamanho_estimado_mb,
        file_checksum_sha256=cena.file_checksum_sha256,
        cog_bucket=cena.cog_bucket,
        cog_key=cena.cog_key,
        thumbnail_key=getattr(cena, "thumbnail_key", None),
        links_conteudo={
            "tiles": f"/api/v1/tiles/{cena.id}/{{z}}/{{x}}/{{y}}.png",
            "quicklook": f"/api/v1/tiles/{cena.id}/quicklook.png",
            "info": f"/api/v1/tiles/{cena.id}/info",
        },
        metadados_stac=dict(getattr(cena, "metadados_stac", None) or {}),
    )


def _construir_projecao_descoberta_05(
    cena: Any,
    *,
    sistema_codigo: str,
    tipo_sensor: str,
) -> CenaRestritaDescobertaOut:
    bbox_05, envelope_05 = calcular_envelope_grade_05(cena.bbox)
    return CenaRestritaDescobertaOut(
        id=cena.id,
        classificacao="RESTRITA",
        sistema_espacial_codigo=sistema_codigo,
        tipo_sensor=tipo_sensor,
        data_aquisicao=cena.data_aquisicao,
        polarizacoes_disponiveis=list(cena.polarizacoes_disponiveis or []),
        bbox_regional_05=bbox_05,
        envelope_regional_05=envelope_05,
        requer_liberacao_acesso=True,
    )


def projetar_cena_para_usuario(
    usuario: Any,
    cena: Any,
    *,
    sistema_codigo: str,
    tipo_sensor: str,
) -> CenaCompletaOut | CenaRestritaDescobertaOut | None:
    """Projeta uma cena STAC conforme perfil, status da conta e escopo de descoberta.

    Retorna None quando a cena RESTRITA deve ser completamente omitida (SILENCIOSO).
    """
    validar_conta_ativa(usuario)

    classificacao = _extrair_valor_enum(getattr(cena, "classificacao", ""))
    if classificacao not in CLASSIFICACOES_VALIDAS:
        raise AcessoNegadoError(
            f"Acesso negado: classificação de cena '{classificacao}' desconhecida (fail-closed)."
        )

    if classificacao == ClassificacaoCena.ABERTA.value:
        return _construir_projecao_completa(
            cena,
            sistema_codigo=sistema_codigo,
            tipo_sensor=tipo_sensor,
        )

    perfil = _extrair_valor_enum(usuario.perfil)
    escopo = _extrair_valor_enum(getattr(usuario, "escopo_descoberta_restrita", ""))
    if escopo not in ESCOPOS_VALIDOS:
        raise AcessoNegadoError(
            f"Acesso negado: escopo de descoberta '{escopo}' inválido (fail-closed)."
        )

    # ENGENHEIRO_COPE possui acesso operacional completo às cenas RESTRITA.
    if perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return _construir_projecao_completa(
            cena,
            sistema_codigo=sistema_codigo,
            tipo_sensor=tipo_sensor,
        )

    # SOLICITANTE com liberação nominal para o ID específico recebe projeção completa.
    if perfil == PerfilUsuario.SOLICITANTE.value and _id_esta_autorizado_para_solicitante(
        usuario, cena.id
    ):
        return _construir_projecao_completa(
            cena,
            sistema_codigo=sistema_codigo,
            tipo_sensor=tipo_sensor,
        )

    # ADMIN (sempre) e SOLICITANTE não autorizado seguem estritamente o escopo.
    if escopo == EscopoDescobertaRestrita.SILENCIOSO.value:
        return None

    if escopo == EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value:
        return _construir_projecao_descoberta_05(
            cena,
            sistema_codigo=sistema_codigo,
            tipo_sensor=tipo_sensor,
        )

    raise AcessoNegadoError("Negação fail-closed ao projetar cena RESTRITA.")


def autorizar_acesso_conteudo_cena(
    usuario: Any,
    cena: Any,
    operacao: OperacaoConteudoCena,
) -> None:
    """Gatekeeper server-side para DOWNLOAD_COG, RECORTE_AOI e VISUALIZAR_TILES."""
    validar_conta_ativa(usuario)

    if not isinstance(operacao, OperacaoConteudoCena):
        raise AcessoNegadoError(f"Operação '{operacao}' não reconhecida (fail-closed).")

    classificacao = _extrair_valor_enum(getattr(cena, "classificacao", ""))
    if classificacao not in CLASSIFICACOES_VALIDAS:
        raise AcessoNegadoError(
            f"Classificação de cena '{classificacao}' desconhecida (fail-closed)."
        )

    if classificacao == ClassificacaoCena.ABERTA.value:
        return

    perfil = _extrair_valor_enum(usuario.perfil)
    escopo = _extrair_valor_enum(getattr(usuario, "escopo_descoberta_restrita", ""))

    # Segregação de funções: ADMIN é SEMPRE bloqueado em conteúdo RESTRITA,
    # mesmo que um ID restrito apareça em cenas_restritas_autorizadas_ids.
    if perfil == PerfilUsuario.ADMIN.value:
        raise SegregacaoAdminError(
            f"Operação '{operacao.value}' bloqueada por segregação de funções: "
            "o perfil ADMIN não pode acessar conteúdo de cenas RESTRITA."
        )

    if perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return

    if perfil == PerfilUsuario.SOLICITANTE.value:
        if _id_esta_autorizado_para_solicitante(usuario, cena.id):
            return
        if escopo == EscopoDescobertaRestrita.SILENCIOSO.value:
            # Resposta indistinguível de cena inexistente para evitar enumeração.
            raise RecursoNaoEncontradoError("Cena não encontrada.")
        if escopo == EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value:
            raise CenaRestritaRequerLiberacaoError()

    raise AcessoNegadoError("Negação fail-closed ao autorizar acesso ao conteúdo da cena.")
