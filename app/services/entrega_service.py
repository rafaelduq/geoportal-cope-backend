"""Motor de Entregas Otimizadas SAR/Óptico, staging TTL, Range 206 e detecção de pico."""

import hashlib
import json
import re
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID, uuid4

from fastapi import BackgroundTasks
from geoalchemy2.shape import from_shape
from shapely.geometry import shape
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import (
    AcessoNegadoError,
    CenaRestritaRequerLiberacaoError,
    ConteudoMaliciosoDetectadoError,
    EntregaExpiradaError,
    FilaExecucaoIndisponivelError,
    JobEntregaNaoProntoError,
    RangeInvalidoError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    SegregacaoAdminError,
)
from app.models.auditoria import DecisaoAuditoria, LogAuditoria, SeveridadeAlerta
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import (
    JobEntrega,
    ModoEntrega,
    PerfilEntrega,
    StatusJobEntrega,
)
from app.models.usuario import PerfilUsuario, Usuario
from app.schemas.cena_stac import OperacaoConteudoCena
from app.schemas.entrega import (
    CriarJobEntregaIn,
    EstimativaEntregaIn,
    EstimativaEntregaOut,
    JobEntregaOut,
    ListaJobsEntregaPaginadaOut,
)
from app.services.audit_service import (
    registrar_alerta_seguranca,
    registrar_evento_auditoria,
)
from app.services.connectors.base import SpaceSystemConnector
from app.services.geo_sanitizer import sanitizar_objeto_geojson
from app.services.permissions import (
    autorizar_acesso_conteudo_cena,
    extrair_geojson_geometria,
    validar_conta_ativa,
)
from app.services.storage_service import (
    BucketRole,
    StorageBackend,
    validar_segregacao_bucket,
)

PADRAO_RANGE_BYTES = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)

FATOR_BRUTO_SAR = Decimal("3.20")
FATOR_BRUTO_OPTICO = Decimal("2.00")


def _identificar_tipo_sensor(cena: CenaStac) -> str:
    sistema = getattr(cena, "sistema_espacial", None)
    if sistema is not None and getattr(sistema, "tipo_sensor", None):
        return str(sistema.tipo_sensor).strip().upper()
    referencia = f"{getattr(cena, 'stac_id', '')} {getattr(cena, 'cog_key', '')}".upper()
    if "SAR" in referencia:
        return "SAR"
    return "OPTICO"


def _arredondar_decimal(valor: Decimal, casas: str = "0.01") -> Decimal:
    return valor.quantize(Decimal(casas), rounding=ROUND_HALF_UP)


def _normalizar_polarizacoes(
    selecionadas: list[str] | None,
    disponiveis: list[str] | None,
) -> tuple[list[str], float]:
    lista_disp = [str(p).strip().upper() for p in (disponiveis or []) if str(p).strip()]
    if not lista_disp:
        lista_disp = ["B1"]

    if not selecionadas:
        return list(lista_disp), 1.0

    conjunto_disp = set(lista_disp)
    escolhidas: list[str] = []
    vistas: set[str] = set()
    for item in selecionadas:
        norm = str(item).strip().upper()
        if not norm:
            continue
        if norm not in conjunto_disp:
            raise RequisicaoInvalidaError(
                f"Polarização ou banda '{norm}' indisponível para esta cena. "
                f"Opções válidas: {', '.join(lista_disp)}."
            )
        if norm not in vistas:
            vistas.add(norm)
            escolhidas.append(norm)

    if not escolhidas:
        raise RequisicaoInvalidaError("Selecione ao menos uma polarização ou banda válida.")

    fator = len(escolhidas) / len(lista_disp)
    return escolhidas, round(fator, 6)


def calcular_estimativa_entrega(
    *,
    cena: CenaStac,
    perfil_entrega: PerfilEntrega,
    modo_entrega: ModoEntrega,
    polarizacoes_selecionadas: list[str] | None,
    geometria_aoi: dict[str, Any] | None,
) -> tuple[EstimativaEntregaOut, dict[str, Any] | None]:
    """Calcula deterministicamente tamanho estimado (MB) e economia de banda (%).

    Retorna também o GeoJSON sanitizado da AOI quando o modo for CLIP_AND_SHIP.
    """
    tipo_sensor = _identificar_tipo_sensor(cena)
    tamanho_cog = Decimal(str(cena.tamanho_estimado_mb))
    if tamanho_cog <= 0:
        tamanho_cog = Decimal("1.00")

    metadados = dict(getattr(cena, "metadados_stac", None) or {})
    tamanho_bruto_meta = metadados.get("tamanho_bruto_mb")
    if tamanho_bruto_meta is not None:
        try:
            tamanho_bruto = Decimal(str(tamanho_bruto_meta))
            if tamanho_bruto < tamanho_cog:
                tamanho_bruto = tamanho_cog
        except Exception:
            tamanho_bruto = tamanho_cog * (
                FATOR_BRUTO_SAR if tipo_sensor == "SAR" else FATOR_BRUTO_OPTICO
            )
    else:
        tamanho_bruto = tamanho_cog * (
            FATOR_BRUTO_SAR if tipo_sensor == "SAR" else FATOR_BRUTO_OPTICO
        )
    tamanho_bruto = _arredondar_decimal(tamanho_bruto)

    polarizacoes_norm, fator_pol = _normalizar_polarizacoes(
        polarizacoes_selecionadas,
        getattr(cena, "polarizacoes_disponiveis", None),
    )

    geojson_aoi_limpo: dict[str, Any] | None = None
    bbox_recorte: list[float] | None = None
    fator_aoi = 1.0

    if modo_entrega == ModoEntrega.CLIP_AND_SHIP:
        if geometria_aoi is None:
            raise RequisicaoInvalidaError(
                "O modo CLIP_AND_SHIP exige o envio do polígono 'geometria_aoi' para recorte."
            )
        aoi_sanitizada = sanitizar_objeto_geojson(geometria_aoi)
        poly_aoi = shape(aoi_sanitizada.geometria)
        poly_cena = shape(extrair_geojson_geometria(getattr(cena, "geometria", None), cena.bbox))
        intersecao = poly_cena.intersection(poly_aoi)
        if intersecao.is_empty or intersecao.area <= 0:
            raise RequisicaoInvalidaError(
                "A AOI de recorte não intersecta a área de cobertura da cena selecionada."
            )
        fator_aoi = max(0.01, min(1.0, float(intersecao.area / max(1e-12, poly_cena.area))))
        fator_aoi = round(fator_aoi, 6)
        geojson_aoi_limpo = aoi_sanitizada.geometria
        bbox_recorte = [float(c) for c in aoi_sanitizada.bbox]
    elif geometria_aoi is not None:
        raise RequisicaoInvalidaError(
            "O parâmetro 'geometria_aoi' deve ser enviado apenas no modo CLIP_AND_SHIP."
        )

    base_perfil = (
        tamanho_cog if perfil_entrega == PerfilEntrega.OPERACIONAL_COG_16BIT else tamanho_bruto
    )
    tamanho_est = _arredondar_decimal(
        base_perfil * Decimal(str(fator_pol)) * Decimal(str(fator_aoi))
    )
    if tamanho_est < Decimal("0.10"):
        tamanho_est = Decimal("0.10")

    economia = Decimal("0.00")
    if tamanho_bruto > 0:
        economia = _arredondar_decimal(
            (Decimal("1") - (tamanho_est / tamanho_bruto)) * Decimal("100")
        )
        economia = max(Decimal("0.00"), min(Decimal("100.00"), economia))

    estimativa = EstimativaEntregaOut(
        cena_stac_id=cena.id,
        perfil_entrega=perfil_entrega,
        modo_entrega=modo_entrega,
        polarizacoes_selecionadas=polarizacoes_norm,
        fator_polarizacoes=fator_pol,
        fator_recorte_aoi=fator_aoi,
        tamanho_original_referencia_mb=tamanho_bruto,
        tamanho_estimado_mb=tamanho_est,
        economia_banda_pct=economia,
        bbox_recorte=bbox_recorte,
    )
    return estimativa, geojson_aoi_limpo


async def autorizar_cena_para_entrega(
    db: AsyncSession,
    *,
    usuario: Usuario,
    cena_id: UUID,
    modo_entrega: ModoEntrega,
    acao_auditoria: str,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> CenaStac:
    """Carrega a cena e aplica guarda fail-closed + auditoria + alerta ETIR."""
    validar_conta_ativa(usuario)
    cena = (await db.execute(select(CenaStac).where(CenaStac.id == cena_id))).scalar_one_or_none()
    if cena is None:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena_id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="CENA_INEXISTENTE",
            detalhes={"modo_entrega": modo_entrega.value},
        )
        await db.commit()
        raise RecursoNaoEncontradoError("Cena não encontrada.")

    operacao = (
        OperacaoConteudoCena.RECORTE_AOI
        if modo_entrega == ModoEntrega.CLIP_AND_SHIP
        else OperacaoConteudoCena.DOWNLOAD_COG
    )

    try:
        autorizar_acesso_conteudo_cena(usuario, cena, operacao)
    except SegregacaoAdminError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": operacao.value, "modo_entrega": modo_entrega.value},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="VIOLACAO_SEGREGACAO_FUNCOES_ADMIN",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Usuário ADMIN ({usuario.email}) tentou executar {acao_auditoria} "
                f"({operacao.value}) sobre a cena RESTRITA ({cena.id})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "operacao": operacao.value},
        )
        await db.commit()
        raise
    except CenaRestritaRequerLiberacaoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": operacao.value, "modo_entrega": modo_entrega.value},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="TENTATIVA_ENTREGA_RESTRITA_SEM_LIBERACAO",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Solicitante sem liberação ({usuario.email}) tentou {acao_auditoria} "
                f"da cena RESTRITA ({cena.id})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "operacao": operacao.value},
        )
        await db.commit()
        raise
    except RecursoNaoEncontradoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": operacao.value, "modo_entrega": modo_entrega.value},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="TENTATIVA_ACESSO_DIRETO_CENA_OCULTA",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa direta de {acao_auditoria} em cena RESTRITA oculta "
                f"sem autorização nominal por {usuario.email}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "operacao": operacao.value},
        )
        await db.commit()
        raise

    return cena


def _montar_artefato_pacote(
    *,
    base_bytes: bytes,
    job: JobEntrega,
    cena: CenaStac,
    origem_camada: str,
) -> bytes:
    """Empacota payload determinístico com metadado de marca d'água forense."""
    cabecalho_meta = {
        "origem_camada": origem_camada,
        "protocolo_entrega": job.protocolo_entrega,
        "cena_id": str(cena.id),
        "perfil_entrega": job.perfil_entrega,
        "modo_entrega": job.modo_entrega,
        "polarizacoes": list(job.polarizacoes_selecionadas or []),
        "bbox_recorte": job.bbox_aoi_recorte,
        "marca_dagua_rastreio_id": job.marca_dagua_rastreio_id,
    }
    manifesto_bytes = json.dumps(cabecalho_meta, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return base_bytes + b"\n--COPE-WM--\n" + manifesto_bytes + b"\n"


async def processar_job_entrega(
    db: AsyncSession,
    *,
    job: JobEntrega,
    cena: CenaStac,
    storage: StorageBackend,
    conector: SpaceSystemConnector,
    settings: Settings,
    geojson_aoi: dict[str, Any] | None = None,
) -> JobEntrega:
    """Executa o preparo em staging-deliveries (Zona 2 COG ou Zona 3 via conector)."""
    job.status = StatusJobEntrega.PROCESSANDO.value
    job.atualizado_em = datetime.now(timezone.utc)
    await db.flush()

    try:
        if job.perfil_entrega == PerfilEntrega.OPERACIONAL_COG_16BIT.value:
            role_cog = validar_segregacao_bucket(cena.classificacao, cena.cog_bucket, settings)
            try:
                base_bytes = await storage.obter_bytes(role_cog, cena.cog_key)
            except RecursoNaoEncontradoError:
                if settings.S3_STORAGE_MODE == "mock":
                    base_bytes = b"II*\x00COG-SINTETICO-ZONA2"
                else:
                    raise

            artefato = _montar_artefato_pacote(
                base_bytes=base_bytes,
                job=job,
                cena=cena,
                origem_camada="ZONA2_COG",
            )
            staging_key = f"entregas/{job.id}/{job.protocolo_entrega.lower()}.cog.tif"
            content_type = "image/tiff"
            expira_em = await storage.gravar_staging(
                staging_key,
                artefato,
                pedido_id=job.pedido_id or job.id,
                destinatario_id=job.solicitante_id,
                ttl_horas=settings.STAGING_TTL_HOURS,
                content_type=content_type,
            )
            bytes_reais = artefato
        else:
            ref_bruta = getattr(cena, "referencia_bruta_zona3", None)
            if not ref_bruta:
                raise RequisicaoInvalidaError(
                    "A cena selecionada não possui referência de produto técnico/bruto na Zona 3."
                )
            tipo_sensor = _identificar_tipo_sensor(cena)
            formato_prod = "SLC-SAFE-ZIP" if tipo_sensor == "SAR" else "GeoTIFF-Tecnico"
            recibo = await conector.buscar_produto_para_staging(
                referencia_bruta_zona3=ref_bruta,
                pedido_id=job.pedido_id or job.id,
                destinatario_id=job.solicitante_id,
                formato_produto=formato_prod,
                recorte_geojson=geojson_aoi,
                staging_bucket=settings.S3_BUCKET_STAGING,
                ttl_horas=settings.STAGING_TTL_HOURS,
            )
            job.referencia_bruta_zona3 = ref_bruta
            staging_key = recibo.staging_key
            content_type = "application/zip" if staging_key.endswith(".zip") else "image/tiff"

            # Garante bytes materializados no staging com a marca d'água nominal
            try:
                base_bytes = await storage.obter_bytes(BucketRole.STAGING, staging_key)
            except RecursoNaoEncontradoError:
                semente = f"ZONA3-TECNICO|{recibo.checksum_sha256}|{formato_prod}".encode("utf-8")
                base_bytes = b"PK\x03\x04SLC-SINTETICO|" + semente

            artefato = _montar_artefato_pacote(
                base_bytes=base_bytes,
                job=job,
                cena=cena,
                origem_camada="ZONA3_CONECTOR_STAGING",
            )
            expira_em = await storage.gravar_staging(
                staging_key,
                artefato,
                pedido_id=job.pedido_id or job.id,
                destinatario_id=job.solicitante_id,
                ttl_horas=settings.STAGING_TTL_HOURS,
                content_type=content_type,
            )
            bytes_reais = artefato

        agora = datetime.now(timezone.utc)
        job.staging_bucket = settings.S3_BUCKET_STAGING
        job.staging_key = staging_key
        job.content_type = content_type
        job.tamanho_bytes = len(bytes_reais)
        job.sha256_pacote = hashlib.sha256(bytes_reais).hexdigest()
        job.expira_em_utc = expira_em
        job.status = StatusJobEntrega.PRONTO.value
        job.concluido_em = agora
        job.atualizado_em = agora
        job.mensagem_erro = None
        await db.flush()
        return job
    except Exception as exc:
        job.status = StatusJobEntrega.FALHOU.value
        job.mensagem_erro = str(getattr(exc, "mensagem", str(exc)))[:500]
        job.atualizado_em = datetime.now(timezone.utc)
        await db.flush()
        raise


async def _executar_job_em_sessao_background(
    *,
    job_id: UUID,
    cena_id: UUID,
    storage: StorageBackend,
    conector: SpaceSystemConnector,
    settings: Settings,
    geojson_aoi: dict[str, Any] | None,
) -> None:
    async with AsyncSessionLocal() as session:
        job = (await session.execute(select(JobEntrega).where(JobEntrega.id == job_id))).scalar_one_or_none()
        cena = (await session.execute(select(CenaStac).where(CenaStac.id == cena_id))).scalar_one_or_none()
        if job is None or cena is None:
            return
        try:
            await processar_job_entrega(
                session,
                job=job,
                cena=cena,
                storage=storage,
                conector=conector,
                settings=settings,
                geojson_aoi=geojson_aoi,
            )
            await session.commit()
        except Exception:
            await session.commit()


class DeliveryJobExecutor(ABC):
    """Interface desacoplada para execução de jobs de entrega (PG inline/background/celery)."""

    @abstractmethod
    async def despachar(
        self,
        db: AsyncSession,
        *,
        job: JobEntrega,
        cena: CenaStac,
        storage: StorageBackend,
        conector: SpaceSystemConnector,
        settings: Settings,
        geojson_aoi: dict[str, Any] | None = None,
        background_tasks: BackgroundTasks | None = None,
    ) -> None:
        """Executa ou agenda o processamento do job."""


class InlineDeliveryExecutor(DeliveryJobExecutor):
    """Executor síncrono na própria requisição (custo zero no Railway DEV)."""

    async def despachar(
        self,
        db: AsyncSession,
        *,
        job: JobEntrega,
        cena: CenaStac,
        storage: StorageBackend,
        conector: SpaceSystemConnector,
        settings: Settings,
        geojson_aoi: dict[str, Any] | None = None,
        background_tasks: BackgroundTasks | None = None,
    ) -> None:
        await processar_job_entrega(
            db,
            job=job,
            cena=cena,
            storage=storage,
            conector=conector,
            settings=settings,
            geojson_aoi=geojson_aoi,
        )


class BackgroundTasksDeliveryExecutor(DeliveryJobExecutor):
    """Executor assíncrono em processo usando FastAPI BackgroundTasks + PostgreSQL."""

    async def despachar(
        self,
        db: AsyncSession,
        *,
        job: JobEntrega,
        cena: CenaStac,
        storage: StorageBackend,
        conector: SpaceSystemConnector,
        settings: Settings,
        geojson_aoi: dict[str, Any] | None = None,
        background_tasks: BackgroundTasks | None = None,
    ) -> None:
        if background_tasks is None:
            await processar_job_entrega(
                db,
                job=job,
                cena=cena,
                storage=storage,
                conector=conector,
                settings=settings,
                geojson_aoi=geojson_aoi,
            )
            return
        background_tasks.add_task(
            _executar_job_em_sessao_background,
            job_id=job.id,
            cena_id=cena.id,
            storage=storage,
            conector=conector,
            settings=settings,
            geojson_aoi=geojson_aoi,
        )


class CeleryDeliveryExecutor(DeliveryJobExecutor):
    """Ponto de extensão fail-closed para Celery + Redis em servidores físicos internos."""

    async def despachar(
        self,
        db: AsyncSession,
        *,
        job: JobEntrega,
        cena: CenaStac,
        storage: StorageBackend,
        conector: SpaceSystemConnector,
        settings: Settings,
        geojson_aoi: dict[str, Any] | None = None,
        background_tasks: BackgroundTasks | None = None,
    ) -> None:
        raise FilaExecucaoIndisponivelError(
            "DELIVERY_EXECUTOR_MODE='celery' exige broker Redis e worker Celery externos ativos (fail-closed)."
        )


def get_delivery_executor(settings: Settings) -> DeliveryJobExecutor:
    """Seleciona o executor de entregas conforme DELIVERY_EXECUTOR_MODE."""
    modo = settings.DELIVERY_EXECUTOR_MODE
    if modo == "inline":
        return InlineDeliveryExecutor()
    if modo == "background":
        return BackgroundTasksDeliveryExecutor()
    if modo == "celery":
        return CeleryDeliveryExecutor()
    raise FilaExecucaoIndisponivelError(
        f"DELIVERY_EXECUTOR_MODE inválido: {modo!r} (fail-closed)."
    )


async def verificar_e_alertar_pico_extracao(
    db: AsyncSession,
    *,
    usuario: Usuario,
    ip_origem: str,
    settings: Settings,
) -> bool:
    """Monitora janela deslizante de extrações/downloads e emite PICO_DOWNLOAD_RECORTE."""
    janela_min = max(1, int(settings.EXTRACTION_SPIKE_WINDOW_MINUTES))
    limiar = max(1, int(settings.EXTRACTION_SPIKE_MAX_JOBS))
    desde = datetime.now(timezone.utc) - timedelta(minutes=janela_min)

    stmt = (
        select(LogAuditoria)
        .where(
            LogAuditoria.usuario_id == usuario.id,
            LogAuditoria.ocorrido_em >= desde,
            LogAuditoria.decisao == DecisaoAuditoria.PERMITIDO.value,
            LogAuditoria.acao.in_(["ENTREGA_CRIAR_JOB", "ENTREGA_DOWNLOAD"]),
        )
        .order_by(desc(LogAuditoria.ocorrido_em))
    )
    logs_janela = list((await db.execute(stmt)).scalars().all())

    # Ignora chunks de continuação (Range com início > 0) para evitar falsos positivos
    logs_relevantes = [
        log
        for log in logs_janela
        if not (isinstance(log.detalhes, dict) and log.detalhes.get("range_continuacao") is True)
    ]

    if len(logs_relevantes) >= limiar:
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="PICO_DOWNLOAD_RECORTE",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Pico de extração detectado para {usuario.email}: "
                f"{len(logs_relevantes)} operações de entrega/download nos últimos "
                f"{janela_min} minuto(s) (limiar: {limiar})."
            ),
            logs_relacionados_ids=[log.id for log in logs_relevantes],
            evidencias={
                "contagem_janela": len(logs_relevantes),
                "janela_minutos": janela_min,
                "limiar": limiar,
            },
        )
        return True
    return False


async def criar_job_entrega(
    db: AsyncSession,
    *,
    usuario: Usuario,
    payload: CriarJobEntregaIn,
    storage: StorageBackend,
    conector: SpaceSystemConnector,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
    background_tasks: BackgroundTasks | None = None,
) -> JobEntregaOut:
    """Valida acesso, calcula economia, cria JobEntrega, despacha executor e checa pico."""
    if payload.modo_entrega == ModoEntrega.SFTP_ASSINCRONO and not payload.destino_sftp_referencia:
        raise RequisicaoInvalidaError(
            "O modo SFTP_ASSINCRONO exige 'destino_sftp_referencia' homologado."
        )

    cena = await autorizar_cena_para_entrega(
        db,
        usuario=usuario,
        cena_id=payload.cena_stac_id,
        modo_entrega=payload.modo_entrega,
        acao_auditoria="ENTREGA_CRIAR_JOB",
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )

    try:
        estimativa, geojson_aoi = calcular_estimativa_entrega(
            cena=cena,
            perfil_entrega=payload.perfil_entrega,
            modo_entrega=payload.modo_entrega,
            polarizacoes_selecionadas=payload.polarizacoes_selecionadas,
            geometria_aoi=payload.geometria_aoi,
        )
    except ConteudoMaliciosoDetectadoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ENTREGA_CRIAR_JOB",
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"categoria_etir": exc.categoria_etir},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir=exc.categoria_etir,
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=f"Payload geoespacial malicioso bloqueado em recorte de entrega ({usuario.email}).",
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id)},
        )
        await db.commit()
        raise

    agora = datetime.now(timezone.utc)
    sufixo = uuid4().hex[:8].upper()
    protocolo = f"ENT-{agora.strftime('%Y%m%d')}-{sufixo}"
    marca_dagua = f"WM-COPE-{agora.strftime('%Y%m%d')}-{uuid4().hex[:16].upper()}"

    job = JobEntrega(
        id=uuid4(),
        protocolo_entrega=protocolo,
        solicitante_id=usuario.id,
        cena_stac_id=cena.id,
        pedido_id=payload.pedido_id,
        perfil_entrega=payload.perfil_entrega.value,
        modo_entrega=payload.modo_entrega.value,
        polarizacoes_selecionadas=list(estimativa.polarizacoes_selecionadas),
        geometria_aoi_recorte=from_shape(shape(geojson_aoi), srid=4326)
        if geojson_aoi is not None
        else None,
        bbox_aoi_recorte=estimativa.bbox_recorte,
        status=StatusJobEntrega.ENFILEIRADO.value,
        tamanho_original_referencia_mb=estimativa.tamanho_original_referencia_mb,
        tamanho_estimado_mb=estimativa.tamanho_estimado_mb,
        economia_banda_pct=estimativa.economia_banda_pct,
        staging_bucket=settings.S3_BUCKET_STAGING,
        staging_key=None,
        content_type="image/tiff",
        tamanho_bytes=None,
        expira_em_utc=None,
        sha256_pacote=None,
        marca_dagua_rastreio_id=marca_dagua,
        referencia_bruta_zona3=None,
        destino_sftp_referencia=payload.destino_sftp_referencia,
        downloads_realizados=0,
        mensagem_erro=None,
        parametros_execucao={
            "fator_polarizacoes": estimativa.fator_polarizacoes,
            "fator_recorte_aoi": estimativa.fator_recorte_aoi,
            "executor_mode": settings.DELIVERY_EXECUTOR_MODE,
        },
        criado_em=agora,
        concluido_em=None,
        atualizado_em=agora,
    )
    db.add(job)
    await db.flush()

    executor = get_delivery_executor(settings)
    await executor.despachar(
        db,
        job=job,
        cena=cena,
        storage=storage,
        conector=conector,
        settings=settings,
        geojson_aoi=geojson_aoi,
        background_tasks=background_tasks,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ENTREGA_CRIAR_JOB",
        recurso_tipo="JOB_ENTREGA",
        recurso_id=str(job.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=f"JOB_{job.status}",
        detalhes={
            "protocolo_entrega": job.protocolo_entrega,
            "cena_id": str(cena.id),
            "perfil_entrega": job.perfil_entrega,
            "modo_entrega": job.modo_entrega,
            "economia_banda_pct": str(job.economia_banda_pct),
            "marca_dagua_rastreio_id": job.marca_dagua_rastreio_id,
        },
    )
    await verificar_e_alertar_pico_extracao(
        db,
        usuario=usuario,
        ip_origem=ip_origem,
        settings=settings,
    )
    await db.commit()
    return JobEntregaOut.de_modelo(job)


async def listar_jobs_entrega(
    db: AsyncSession,
    *,
    usuario: Usuario,
    status_filtro: StatusJobEntrega | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListaJobsEntregaPaginadaOut:
    """Lista jobs de entrega respeitando titularidade (SOLICITANTE vê apenas os próprios)."""
    validar_conta_ativa(usuario)
    condicoes = []
    if usuario.perfil == PerfilUsuario.SOLICITANTE.value:
        condicoes.append(JobEntrega.solicitante_id == usuario.id)
    elif usuario.perfil == PerfilUsuario.ADMIN.value:
        # Segregação: ADMIN enxerga apenas os próprios jobs solicitados para cenas ABERTA
        condicoes.append(JobEntrega.solicitante_id == usuario.id)

    if status_filtro is not None:
        condicoes.append(JobEntrega.status == status_filtro.value)

    stmt_count = select(func.count(JobEntrega.id))
    stmt_itens = select(JobEntrega).order_by(desc(JobEntrega.criado_em))
    for cond in condicoes:
        stmt_count = stmt_count.where(cond)
        stmt_itens = stmt_itens.where(cond)

    total = int((await db.execute(stmt_count)).scalar_one() or 0)
    stmt_itens = stmt_itens.limit(limit).offset(offset)
    jobs = list((await db.execute(stmt_itens)).scalars().all())
    return ListaJobsEntregaPaginadaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=[JobEntregaOut.de_modelo(j) for j in jobs],
    )


async def obter_job_entrega_autorizado(
    db: AsyncSession,
    *,
    job_id: UUID,
    usuario: Usuario,
    acao_auditoria: str,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> tuple[JobEntrega, CenaStac]:
    """Valida titularidade do job e revalida autorização atual sobre a cena vinculada."""
    validar_conta_ativa(usuario)
    job = (await db.execute(select(JobEntrega).where(JobEntrega.id == job_id))).scalar_one_or_none()
    if job is None:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(job_id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="JOB_INEXISTENTE",
        )
        await db.commit()
        raise RecursoNaoEncontradoError("Job de entrega não encontrado.")

    eh_dono = job.solicitante_id == usuario.id
    eh_engenheiro = usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value
    if not eh_dono and not eh_engenheiro:
        # Se for ADMIN tentando acessar job de terceiro em cena RESTRITA, primeiro checamos segregação
        cena_check = (
            await db.execute(select(CenaStac).where(CenaStac.id == job.cena_stac_id))
        ).scalar_one_or_none()
        if (
            usuario.perfil == PerfilUsuario.ADMIN.value
            and cena_check is not None
            and cena_check.classificacao == ClassificacaoCena.RESTRITA.value
        ):
            await autorizar_cena_para_entrega(
                db,
                usuario=usuario,
                cena_id=job.cena_stac_id,
                modo_entrega=ModoEntrega(job.modo_entrega),
                acao_auditoria=acao_auditoria,
                correlation_id=correlation_id,
                ip_origem=ip_origem,
                user_agent=user_agent,
            )
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(job.id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="ISOLAMENTO_SOLICITANTE_VIOLADO",
            detalhes={"solicitante_dono_id": str(job.solicitante_id)},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="ACESSO_FORA_ESCOPO",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa de acesso indevido ao job de entrega ({job.protocolo_entrega}) "
                f"pertencente a outro usuário por {usuario.email}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"job_id": str(job.id), "dono_id": str(job.solicitante_id)},
        )
        await db.commit()
        raise AcessoNegadoError(
            "Acesso negado: você não possui permissão para acessar esta entrega."
        )

    cena = await autorizar_cena_para_entrega(
        db,
        usuario=usuario,
        cena_id=job.cena_stac_id,
        modo_entrega=ModoEntrega(job.modo_entrega),
        acao_auditoria=acao_auditoria,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    return job, cena


def parsear_header_range(range_header: str, total_bytes: int) -> tuple[int, int]:
    """Interpreta cabeçalho HTTP 'Range: bytes=...' retornando intervalo inclusivo [inicio, fim]."""
    if total_bytes <= 0:
        raise RangeInvalidoError(total_bytes=0)

    valor = range_header.strip()
    match = PADRAO_RANGE_BYTES.match(valor)
    if not match:
        raise RangeInvalidoError(
            "Cabeçalho Range malformado. Use o formato 'bytes=inicio-fim'.",
            total_bytes=total_bytes,
        )

    inicio_str, fim_str = match.group(1), match.group(2)
    if not inicio_str and not fim_str:
        raise RangeInvalidoError(total_bytes=total_bytes)

    if not inicio_str:
        sufixo = int(fim_str)
        if sufixo <= 0:
            raise RangeInvalidoError(total_bytes=total_bytes)
        inicio = max(0, total_bytes - sufixo)
        fim = total_bytes - 1
        return inicio, fim

    inicio = int(inicio_str)
    if inicio >= total_bytes:
        raise RangeInvalidoError(total_bytes=total_bytes)

    if not fim_str:
        fim = total_bytes - 1
    else:
        fim = int(fim_str)
        if fim < inicio:
            raise RangeInvalidoError(total_bytes=total_bytes)
        if fim >= total_bytes:
            fim = total_bytes - 1

    return inicio, fim


async def executar_download_entrega(
    db: AsyncSession,
    *,
    job_id: UUID,
    usuario: Usuario,
    range_header: str | None,
    storage: StorageBackend,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> tuple[int, bytes, dict[str, str], str]:
    """Prepara resposta HTTP (200 ou 206) com TTL fail-closed, SHA-256 e detecção de pico."""
    job, cena = await obter_job_entrega_autorizado(
        db,
        job_id=job_id,
        usuario=usuario,
        acao_auditoria="ENTREGA_DOWNLOAD",
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )

    agora = datetime.now(timezone.utc)
    expira_em = job.expira_em_utc
    if expira_em is not None and expira_em.tzinfo is None:
        expira_em = expira_em.replace(tzinfo=timezone.utc)

    if job.status == StatusJobEntrega.EXPIRADO.value or (expira_em is not None and agora >= expira_em):
        job.status = StatusJobEntrega.EXPIRADO.value
        job.atualizado_em = agora
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ENTREGA_DOWNLOAD",
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(job.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="ENTREGA_STAGING_EXPIRADA",
        )
        await db.commit()
        raise EntregaExpiradaError()

    if job.status != StatusJobEntrega.PRONTO.value or not job.staging_key:
        raise JobEntregaNaoProntoError()

    try:
        total_bytes = await storage.obter_tamanho_staging(job.staging_key)
        if range_header and range_header.strip():
            inicio, fim = parsear_header_range(range_header, total_bytes)
            iterador = await storage.abrir_stream_staging(
                job.staging_key, inicio=inicio, fim=fim
            )
            status_http = 206
            eh_continuacao = inicio > 0
        else:
            iterador = await storage.abrir_stream_staging(
                job.staging_key, inicio=None, fim=None
            )
            inicio, fim = 0, max(0, total_bytes - 1)
            status_http = 200
            eh_continuacao = False
    except EntregaExpiradaError:
        job.status = StatusJobEntrega.EXPIRADO.value
        job.atualizado_em = agora
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ENTREGA_DOWNLOAD",
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(job.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="ENTREGA_STAGING_EXPIRADA",
        )
        await db.commit()
        raise

    tamanho_entregue = (fim - inicio + 1) if total_bytes > 0 else 0
    sha256_valor = job.sha256_pacote
    if not sha256_valor:
        hasher = hashlib.sha256()
        async for bloco in await storage.abrir_stream_staging(
            job.staging_key, inicio=None, fim=None
        ):
            hasher.update(bloco)
        sha256_valor = hasher.hexdigest()

    if not eh_continuacao:
        job.downloads_realizados = int(job.downloads_realizados or 0) + 1
        job.atualizado_em = agora

    extensao = "zip" if job.content_type == "application/zip" else "tif"
    nome_arquivo = f"{job.protocolo_entrega}.{extensao}"
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(tamanho_entregue),
        "Content-Disposition": f'attachment; filename="{nome_arquivo}"',
        "X-Content-SHA256": str(sha256_valor),
        "X-Marca-Dagua-Rastreio": job.marca_dagua_rastreio_id,
        "X-Content-Type-Options": "nosniff",
    }
    if status_http == 206:
        headers["Content-Range"] = f"bytes {inicio}-{fim}/{total_bytes}"

    if cena.classificacao == ClassificacaoCena.RESTRITA.value:
        headers["Cache-Control"] = "private, no-store, max-age=0"
        headers["Pragma"] = "no-cache"
    else:
        headers["Cache-Control"] = "private, max-age=60"

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ENTREGA_DOWNLOAD",
        recurso_tipo="JOB_ENTREGA",
        recurso_id=str(job.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="DOWNLOAD_PARCIAL_206" if status_http == 206 else "DOWNLOAD_COMPLETO_200",
        detalhes={
            "protocolo_entrega": job.protocolo_entrega,
            "status_http": status_http,
            "bytes_entregues": tamanho_entregue,
            "range_continuacao": eh_continuacao,
            "marca_dagua_rastreio_id": job.marca_dagua_rastreio_id,
        },
    )
    if not eh_continuacao:
        await verificar_e_alertar_pico_extracao(
            db,
            usuario=usuario,
            ip_origem=ip_origem,
            settings=settings,
        )
    await db.commit()
    return status_http, iterador, headers, job.content_type
