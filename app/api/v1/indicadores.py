"""Endpoint agregado do Painel de Indicadores (GET /api/v1/indicadores)."""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.models.auditoria import DecisaoAuditoria
from app.models.usuario import Usuario
from app.schemas.indicadores import (
    FiltroSensorIndicadores,
    IndicadoresResponseOut,
    PeriodoIndicadores,
)
from app.services.audit_service import registrar_evento_auditoria
from app.services.indicadores_service import obter_indicadores_painel

router = APIRouter(prefix="/indicadores", tags=["Painel de Indicadores"])


@router.get(
    "",
    response_model=IndicadoresResponseOut,
    summary="Agrega KPIs, funil, tempos, sensores, entregas e governança com segregação zero-leak por perfil",
)
async def obter_indicadores(
    request: Request,
    periodo: PeriodoIndicadores = Query(
        default=PeriodoIndicadores.TRINTA_DIAS,
        description="Janela temporal da agregação: 7d, 30d, 90d ou tudo.",
    ),
    sensor: FiltroSensorIndicadores = Query(
        default=FiltroSensorIndicadores.TODOS,
        description="Filtro macro por família de sensor: TODOS, SAR, OPTICO ou COMERCIAL.",
    ),
    limite_rastreabilidade: int = Query(
        default=50,
        ge=1,
        le=50,
        description="Quantidade máxima de pedidos retornados na rastreabilidade recente (1 a 50).",
    ),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> IndicadoresResponseOut:
    resultado = await obter_indicadores_painel(
        db,
        usuario=usuario,
        settings=settings,
        periodo=periodo,
        sensor=sensor,
        limite_rastreabilidade=limite_rastreabilidade,
    )

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="INDICADORES_CONSULTAR",
        recurso_tipo="PAINEL_INDICADORES",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="CONSULTA_AGREGADA",
        detalhes={
            "escopo_perfil": usuario.perfil,
            "periodo": periodo.value,
            "sensor": sensor.value,
        },
    )
    await db.commit()
    return resultado
