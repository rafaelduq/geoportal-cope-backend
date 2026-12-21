"""Serviço append-only de auditoria e emissão de alertas ETIR."""

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.schemas.auditoria import (
    AlertaSegurancaOut,
    LogAuditoriaOut,
    PacoteIncidenteETIR,
)


def calcular_hash_evento_auditoria(payload: dict[str, Any]) -> str:
    """Gera hash SHA-256 canônico para detecção de adulteração."""
    serializado = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serializado.encode("utf-8")).hexdigest()


async def registrar_evento_auditoria(
    db: AsyncSession,
    *,
    correlation_id: str,
    usuario_id: UUID | None,
    perfil_snapshot: str,
    status_conta_snapshot: str,
    ip_origem: str,
    user_agent: str,
    acao: str,
    recurso_tipo: str,
    recurso_id: str | None = None,
    classificacao_recurso: str | None = None,
    decisao: DecisaoAuditoria,
    motivo_codigo: str | None = None,
    detalhes: dict[str, Any] | None = None,
) -> LogAuditoria:
    """Insere um registro imutável em logs_auditoria (sem UPDATE/DELETE)."""
    agora = datetime.now(timezone.utc)
    detalhes_seguros = dict(detalhes or {})
    payload_hash = {
        "ocorrido_em": agora.isoformat(),
        "correlation_id": correlation_id,
        "usuario_id": str(usuario_id) if usuario_id else None,
        "perfil_snapshot": perfil_snapshot,
        "status_conta_snapshot": status_conta_snapshot,
        "ip_origem": ip_origem,
        "acao": acao,
        "recurso_tipo": recurso_tipo,
        "recurso_id": recurso_id,
        "classificacao_recurso": classificacao_recurso,
        "decisao": decisao.value,
        "motivo_codigo": motivo_codigo,
        "detalhes": detalhes_seguros,
    }
    log = LogAuditoria(
        id=uuid4(),
        ocorrido_em=agora,
        correlation_id=correlation_id,
        usuario_id=usuario_id,
        perfil_snapshot=perfil_snapshot,
        status_conta_snapshot=status_conta_snapshot,
        ip_origem=ip_origem or "desconhecido",
        user_agent=(user_agent or "")[:512],
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        classificacao_recurso=classificacao_recurso,
        decisao=decisao.value,
        motivo_codigo=motivo_codigo,
        detalhes=detalhes_seguros,
        hash_evento_sha256=calcular_hash_evento_auditoria(payload_hash),
    )
    db.add(log)
    await db.flush()
    return log


async def registrar_alerta_seguranca(
    db: AsyncSession,
    *,
    severidade: SeveridadeAlerta,
    categoria_etir: str,
    usuario_id: UUID | None,
    ip_origem: str | None,
    resumo_ptbr: str,
    logs_relacionados_ids: list[UUID] | None = None,
    evidencias: dict[str, Any] | None = None,
) -> AlertaSeguranca:
    """Cria alerta estruturado pronto para exportação PacoteIncidenteETIR."""
    agora = datetime.now(timezone.utc)
    sufixo = uuid4().hex[:8].upper()
    codigo_incidente = f"ETIR-{agora.strftime('%Y%m%d')}-{sufixo}"
    alerta = AlertaSeguranca(
        id=uuid4(),
        codigo_incidente=codigo_incidente,
        criado_em=agora,
        severidade=severidade.value,
        categoria_etir=categoria_etir,
        status=StatusAlerta.ABERTO.value,
        usuario_id=usuario_id,
        ip_origem=ip_origem,
        resumo_ptbr=resumo_ptbr,
        logs_relacionados_ids=list(logs_relacionados_ids or []),
        evidencias=dict(evidencias or {}),
    )
    db.add(alerta)
    await db.flush()
    return alerta


def montar_pacote_incidente_etir(
    *,
    alerta: AlertaSeguranca | AlertaSegurancaOut,
    logs: list[LogAuditoria | LogAuditoriaOut],
    resumo_tecnico_ptbr: str | None = None,
) -> PacoteIncidenteETIR:
    """Exporta um alerta e seus logs relacionados como PacoteIncidenteETIR verificável."""
    alerta_out = (
        alerta if isinstance(alerta, AlertaSegurancaOut) else AlertaSegurancaOut.model_validate(alerta)
    )
    logs_out = [
        item if isinstance(item, LogAuditoriaOut) else LogAuditoriaOut.model_validate(item)
        for item in logs
    ]
    return PacoteIncidenteETIR.gerar_pacote(
        alerta=alerta_out,
        logs=logs_out,
        resumo_tecnico_ptbr=resumo_tecnico_ptbr,
    )
