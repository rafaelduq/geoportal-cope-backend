"""Serviço de consulta/exportação de auditoria append-only, alertas e PacoteIncidenteETIR."""

import csv
import io
import json
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import RecursoNaoEncontradoError
from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.models.usuario import Usuario
from app.schemas.admin import (
    AtualizarStatusAlertaIn,
    ListaAlertasSegurancaOut,
    ListaLogsAuditoriaOut,
)
from app.schemas.auditoria import (
    AlertaSegurancaOut,
    LogAuditoriaOut,
    PacoteIncidenteETIR,
)
from app.services.audit_service import (
    montar_pacote_incidente_etir,
    registrar_evento_auditoria,
)
from app.services.geo_sanitizer import validar_texto_livre_seguro


def _sanitizar_celula_csv(valor: object) -> str:
    """Neutraliza CSV formula injection prefixando apóstrofo em caracteres perigosos."""
    texto = "" if valor is None else str(valor)
    if texto and texto[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{texto}"
    return texto


def _aplicar_filtros_logs(
    stmt,
    *,
    usuario_id: UUID | None = None,
    acao: str | None = None,
    recurso_tipo: str | None = None,
    recurso_id: str | None = None,
    decisao: DecisaoAuditoria | None = None,
    correlation_id: str | None = None,
    inicio_utc: datetime | None = None,
    fim_utc: datetime | None = None,
):
    if usuario_id is not None:
        stmt = stmt.where(LogAuditoria.usuario_id == usuario_id)
    if acao and acao.strip():
        stmt = stmt.where(LogAuditoria.acao == acao.strip().upper())
    if recurso_tipo and recurso_tipo.strip():
        stmt = stmt.where(LogAuditoria.recurso_tipo == recurso_tipo.strip().upper())
    if recurso_id and recurso_id.strip():
        stmt = stmt.where(LogAuditoria.recurso_id == recurso_id.strip())
    if decisao is not None:
        stmt = stmt.where(LogAuditoria.decisao == decisao.value)
    if correlation_id and correlation_id.strip():
        stmt = stmt.where(LogAuditoria.correlation_id == correlation_id.strip())
    if inicio_utc is not None:
        stmt = stmt.where(LogAuditoria.ocorrido_em >= inicio_utc)
    if fim_utc is not None:
        stmt = stmt.where(LogAuditoria.ocorrido_em <= fim_utc)
    return stmt


async def listar_logs_auditoria(
    db: AsyncSession,
    *,
    usuario_id: UUID | None = None,
    acao: str | None = None,
    recurso_tipo: str | None = None,
    recurso_id: str | None = None,
    decisao: DecisaoAuditoria | None = None,
    correlation_id: str | None = None,
    inicio_utc: datetime | None = None,
    fim_utc: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListaLogsAuditoriaOut:
    """Consulta paginada e filtrável de logs_auditoria (estritamente leitura)."""
    stmt_count = _aplicar_filtros_logs(
        select(func.count(LogAuditoria.id)),
        usuario_id=usuario_id,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        decisao=decisao,
        correlation_id=correlation_id,
        inicio_utc=inicio_utc,
        fim_utc=fim_utc,
    )
    stmt_itens = _aplicar_filtros_logs(
        select(LogAuditoria),
        usuario_id=usuario_id,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        decisao=decisao,
        correlation_id=correlation_id,
        inicio_utc=inicio_utc,
        fim_utc=fim_utc,
    ).order_by(desc(LogAuditoria.ocorrido_em)).limit(limit).offset(offset)

    total = int((await db.execute(stmt_count)).scalar_one() or 0)
    itens = list((await db.execute(stmt_itens)).scalars().all())
    return ListaLogsAuditoriaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=[LogAuditoriaOut.model_validate(item) for item in itens],
    )


async def exportar_logs_auditoria(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    formato: Literal["json", "csv"],
    usuario_id: UUID | None = None,
    acao: str | None = None,
    recurso_tipo: str | None = None,
    recurso_id: str | None = None,
    decisao: DecisaoAuditoria | None = None,
    correlation_id: str | None = None,
    inicio_utc: datetime | None = None,
    fim_utc: datetime | None = None,
    limit: int = 1000,
    correlation_req_id: str,
    ip_origem: str,
    user_agent: str,
) -> tuple[bytes, str, str]:
    """Exporta logs filtrados em JSON ou CSV (anti-CSV-injection) e audita a exportação."""
    resultado = await listar_logs_auditoria(
        db,
        usuario_id=usuario_id,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        decisao=decisao,
        correlation_id=correlation_id,
        inicio_utc=inicio_utc,
        fim_utc=fim_utc,
        limit=limit,
        offset=0,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_req_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_LOGS_EXPORTAR",
        recurso_tipo="LOGS_AUDITORIA",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=f"EXPORTACAO_{formato.upper()}",
        detalhes={"formato": formato, "quantidade_registros": len(resultado.itens)},
    )
    await db.commit()

    timestamp_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if formato == "json":
        payload = [item.model_dump(mode="json") for item in resultado.itens]
        corpo = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return corpo, "application/json", f"logs_auditoria_{timestamp_slug}.json"

    buffer = io.StringIO()
    campos = [
        "id",
        "ocorrido_em",
        "correlation_id",
        "usuario_id",
        "perfil_snapshot",
        "status_conta_snapshot",
        "ip_origem",
        "acao",
        "recurso_tipo",
        "recurso_id",
        "classificacao_recurso",
        "decisao",
        "motivo_codigo",
        "hash_evento_sha256",
        "detalhes_json",
    ]
    writer = csv.writer(buffer)
    writer.writerow(campos)
    for item in resultado.itens:
        writer.writerow(
            [
                _sanitizar_celula_csv(item.id),
                _sanitizar_celula_csv(item.ocorrido_em.isoformat()),
                _sanitizar_celula_csv(item.correlation_id),
                _sanitizar_celula_csv(item.usuario_id),
                _sanitizar_celula_csv(item.perfil_snapshot),
                _sanitizar_celula_csv(item.status_conta_snapshot),
                _sanitizar_celula_csv(item.ip_origem),
                _sanitizar_celula_csv(item.acao),
                _sanitizar_celula_csv(item.recurso_tipo),
                _sanitizar_celula_csv(item.recurso_id),
                _sanitizar_celula_csv(item.classificacao_recurso),
                _sanitizar_celula_csv(item.decisao.value),
                _sanitizar_celula_csv(item.motivo_codigo),
                _sanitizar_celula_csv(item.hash_evento_sha256),
                _sanitizar_celula_csv(json.dumps(item.detalhes, ensure_ascii=False)),
            ]
        )
    return (
        buffer.getvalue().encode("utf-8"),
        "text/csv; charset=utf-8",
        f"logs_auditoria_{timestamp_slug}.csv",
    )


async def listar_alertas_seguranca(
    db: AsyncSession,
    *,
    severidade: SeveridadeAlerta | None = None,
    status: StatusAlerta | None = None,
    categoria_etir: str | None = None,
    usuario_id: UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListaAlertasSegurancaOut:
    """Listagem paginada e filtrável dos alertas de segurança ETIR."""
    stmt_count = select(func.count(AlertaSeguranca.id))
    stmt_itens = select(AlertaSeguranca).order_by(desc(AlertaSeguranca.criado_em))

    filtros = []
    if severidade is not None:
        filtros.append(AlertaSeguranca.severidade == severidade.value)
    if status is not None:
        filtros.append(AlertaSeguranca.status == status.value)
    if categoria_etir and categoria_etir.strip():
        filtros.append(AlertaSeguranca.categoria_etir == categoria_etir.strip().upper())
    if usuario_id is not None:
        filtros.append(AlertaSeguranca.usuario_id == usuario_id)

    for cond in filtros:
        stmt_count = stmt_count.where(cond)
        stmt_itens = stmt_itens.where(cond)

    total = int((await db.execute(stmt_count)).scalar_one() or 0)
    itens = list((await db.execute(stmt_itens.limit(limit).offset(offset))).scalars().all())
    return ListaAlertasSegurancaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=[AlertaSegurancaOut.model_validate(a) for a in itens],
    )


async def atualizar_status_alerta(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    alerta_id: UUID,
    payload: AtualizarStatusAlertaIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> AlertaSegurancaOut:
    """Atualiza status de alerta preservando histórico interno e auditando a decisão."""
    alerta = (
        await db.execute(select(AlertaSeguranca).where(AlertaSeguranca.id == alerta_id))
    ).scalar_one_or_none()
    if alerta is None:
        raise RecursoNaoEncontradoError("Alerta de segurança não encontrado.")

    observacao = validar_texto_livre_seguro(payload.observacao, "observacao")
    status_anterior = alerta.status
    alerta.status = payload.novo_status.value

    evidencias = dict(alerta.evidencias or {})
    historico = list(evidencias.get("historico_status") or [])
    historico.append(
        {
            "status_anterior": status_anterior,
            "status_novo": alerta.status,
            "ator_id": str(admin_ator.id),
            "em_utc": datetime.now(timezone.utc).isoformat(),
            "observacao": observacao,
        }
    )
    evidencias["historico_status"] = historico
    alerta.evidencias = evidencias

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_ALERTA_ATUALIZAR_STATUS",
        recurso_tipo="ALERTA_SEGURANCA",
        recurso_id=str(alerta.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=f"ALERTA_{alerta.status}",
        detalhes={
            "codigo_incidente": alerta.codigo_incidente,
            "status_anterior": status_anterior,
            "status_novo": alerta.status,
            "observacao": observacao,
        },
    )
    await db.commit()
    return AlertaSegurancaOut.model_validate(alerta)


async def exportar_pacote_etir(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    alerta_id: UUID,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PacoteIncidenteETIR:
    """Gera PacoteIncidenteETIR verificável com manifesto SHA-256 e audita a exportação."""
    alerta = (
        await db.execute(select(AlertaSeguranca).where(AlertaSeguranca.id == alerta_id))
    ).scalar_one_or_none()
    if alerta is None:
        raise RecursoNaoEncontradoError("Alerta de segurança não encontrado.")

    ids_logs = [UUID(str(item)) for item in (alerta.logs_relacionados_ids or ())]
    if ids_logs:
        logs = list(
            (await db.execute(select(LogAuditoria).where(LogAuditoria.id.in_(ids_logs))))
            .scalars()
            .all()
        )
    else:
        logs = []

    if alerta.status in {StatusAlerta.ABERTO.value, StatusAlerta.EM_ANALISE.value}:
        alerta.status = StatusAlerta.EXPORTADO_ETIR.value

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_EXPORTAR_PACOTE_ETIR",
        recurso_tipo="ALERTA_SEGURANCA",
        recurso_id=str(alerta.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="PACOTE_ETIR_EXPORTADO",
        detalhes={
            "codigo_incidente": alerta.codigo_incidente,
            "quantidade_logs_vinculados": len(logs),
        },
    )
    pacote = montar_pacote_incidente_etir(alerta=alerta, logs=logs)
    await db.commit()
    return pacote
