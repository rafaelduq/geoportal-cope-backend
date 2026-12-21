"""Endpoint server-side de validação e sanitização de AOI (.geojson/.kml)."""

import hashlib
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import (
    ArquivoGeoInvalidoError,
    ConteudoMaliciosoDetectadoError,
    LimiteUploadExcedidoError,
)
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.usuario import Usuario
from app.schemas.geometria import AoiSanitizadaOut
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.geo_sanitizer import ler_upload_com_limite, sanitizar_bytes_aoi
from app.services.storage_service import get_storage_service

router = APIRouter(prefix="/aoi", tags=["Sanitização de AOI"])


@router.post(
    "/validar",
    response_model=AoiSanitizadaOut,
    summary="Sanitiza e valida upload .geojson/.kml (limite 5 MB, anti-XXE/XSS/prototype pollution)",
)
async def validar_upload_aoi(
    request: Request,
    arquivo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> AoiSanitizadaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    storage = get_storage_service(settings)
    nome_arquivo = (arquivo.filename or "sem_nome").strip()
    chave_quarentena: str | None = None
    sha256_hex: str | None = None

    try:
        conteudo = await ler_upload_com_limite(arquivo, settings.MAX_GEO_UPLOAD_MB)
        sha256_hex = hashlib.sha256(conteudo).hexdigest()
        agora = datetime.now(timezone.utc)
        chave_quarentena = (
            f"quarentena/{agora.strftime('%Y/%m/%d')}/{correlation_id}_{sha256_hex[:16]}.bin"
        )
        await storage.gravar_quarentena(
            chave_quarentena,
            conteudo,
            sha256_hex=sha256_hex,
            content_type=arquivo.content_type or "application/octet-stream",
        )
        resultado = sanitizar_bytes_aoi(nome_arquivo, conteudo)
    except LimiteUploadExcedidoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="AOI_VALIDAR_UPLOAD",
            recurso_tipo="UPLOAD_AOI",
            recurso_id=nome_arquivo[:128],
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"limite_mb": settings.MAX_GEO_UPLOAD_MB, "nome_arquivo": nome_arquivo[:128]},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="VIOLACAO_LIMITE_UPLOAD_AOI",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=f"Upload AOI excedeu o limite de {settings.MAX_GEO_UPLOAD_MB} MB ({nome_arquivo[:64]}).",
            logs_relacionados_ids=[log.id],
            evidencias={"nome_arquivo": nome_arquivo[:128], "limite_mb": settings.MAX_GEO_UPLOAD_MB},
        )
        await db.commit()
        raise
    except ConteudoMaliciosoDetectadoError as exc:
        # Retém evidência na quarentena para análise forense ETIR.
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="AOI_VALIDAR_UPLOAD",
            recurso_tipo="UPLOAD_AOI",
            recurso_id=nome_arquivo[:128],
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={
                "nome_arquivo": nome_arquivo[:128],
                "sha256": sha256_hex,
                "chave_quarentena": chave_quarentena,
                "categoria_etir": exc.categoria_etir,
            },
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir=exc.categoria_etir,
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Payload malicioso bloqueado no upload AOI ({exc.categoria_etir}) "
                f"enviado por {usuario.email}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={
                "nome_arquivo": nome_arquivo[:128],
                "sha256": sha256_hex,
                "chave_quarentena_retida": chave_quarentena,
                "detalhe": exc.mensagem,
            },
        )
        await db.commit()
        raise
    except ArquivoGeoInvalidoError as exc:
        if chave_quarentena:
            await storage.remover_quarentena(chave_quarentena)
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="AOI_VALIDAR_UPLOAD",
            recurso_tipo="UPLOAD_AOI",
            recurso_id=nome_arquivo[:128],
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"nome_arquivo": nome_arquivo[:128], "sha256": sha256_hex},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.BAIXA,
            categoria_etir="UPLOAD_AOI_INVALIDO",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=f"Upload AOI inválido rejeitado ({nome_arquivo[:64]}): {exc.mensagem}",
            logs_relacionados_ids=[log.id],
            evidencias={"nome_arquivo": nome_arquivo[:128], "sha256": sha256_hex},
        )
        await db.commit()
        raise

    if chave_quarentena:
        await storage.remover_quarentena(chave_quarentena)

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="AOI_VALIDAR_UPLOAD",
        recurso_tipo="UPLOAD_AOI",
        recurso_id=nome_arquivo[:128],
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="AOI_SANITIZADA",
        detalhes={
            "formato_origem": resultado.formato_origem.value,
            "sha256": sha256_hex,
            "area_km2_aprox": resultado.area_km2_aprox,
            "num_vertices": resultado.num_vertices,
        },
    )
    await db.commit()
    return resultado
