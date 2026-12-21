"""Schemas de auditoria append-only e exportação PacoteIncidenteETIR."""

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta, StatusAlerta


class LogAuditoriaOut(BaseModel):
    """Representação serializável de um evento append-only."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    ocorrido_em: datetime
    correlation_id: str
    usuario_id: UUID | None = None
    perfil_snapshot: str
    status_conta_snapshot: str
    ip_origem: str
    user_agent: str
    acao: str
    recurso_tipo: str
    recurso_id: str | None = None
    classificacao_recurso: str | None = None
    decisao: DecisaoAuditoria
    motivo_codigo: str | None = None
    detalhes: dict[str, Any] = Field(default_factory=dict)
    hash_evento_sha256: str


class AlertaSegurancaOut(BaseModel):
    """Representação de um alerta de segurança."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    codigo_incidente: str
    criado_em: datetime
    severidade: SeveridadeAlerta
    categoria_etir: str
    status: StatusAlerta
    usuario_id: UUID | None = None
    ip_origem: str | None = None
    resumo_ptbr: str
    logs_relacionados_ids: list[UUID] = Field(default_factory=list)
    evidencias: dict[str, Any] = Field(default_factory=dict)


class PacoteIncidenteETIR(BaseModel):
    """Pacote forense verificável pronto para envio à ETIR."""

    model_config = ConfigDict(extra="forbid")

    versao_esquema: str = "1.0"
    gerado_em_utc: datetime
    alerta: AlertaSegurancaOut
    linha_do_tempo_logs: list[LogAuditoriaOut]
    resumo_tecnico_ptbr: str
    manifesto_integridade_sha256: str

    @classmethod
    def gerar_pacote(
        cls,
        *,
        alerta: AlertaSegurancaOut,
        logs: list[LogAuditoriaOut],
        resumo_tecnico_ptbr: str | None = None,
        gerado_em_utc: datetime | None = None,
    ) -> "PacoteIncidenteETIR":
        """Constrói o pacote e calcula o SHA-256 canônico de integridade."""
        timestamp = gerado_em_utc or datetime.now(timezone.utc)
        resumo = resumo_tecnico_ptbr or alerta.resumo_ptbr
        logs_ordenados = sorted(logs, key=lambda item: (item.ocorrido_em, str(item.id)))
        payload_canonico = {
            "versao_esquema": "1.0",
            "alerta": alerta.model_dump(mode="json"),
            "linha_do_tempo_logs": [log.model_dump(mode="json") for log in logs_ordenados],
            "resumo_tecnico_ptbr": resumo,
        }
        digest = hashlib.sha256(
            json.dumps(payload_canonico, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        return cls(
            versao_esquema="1.0",
            gerado_em_utc=timestamp,
            alerta=alerta,
            linha_do_tempo_logs=logs_ordenados,
            resumo_tecnico_ptbr=resumo,
            manifesto_integridade_sha256=digest,
        )
