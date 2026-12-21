"""Endpoints de sistemas espaciais cadastrados dinamicamente no banco."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import Usuario
from app.schemas.sistema_espacial import SistemaEspacialOut

router = APIRouter(prefix="/sistemas", tags=["Sistemas Espaciais"])


@router.get(
    "",
    response_model=list[SistemaEspacialOut],
    summary="Lista sistemas espaciais cadastrados dinamicamente",
)
async def listar_sistemas_espaciais(
    tipo_sensor: str | None = Query(default=None, description="Ex.: SAR, OPTICO, MULTIESPECTRAL"),
    apenas_ativos: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
    _: Usuario = Depends(get_current_active_user),
) -> list[SistemaEspacialOut]:
    stmt = select(SistemaEspacial)
    if apenas_ativos:
        stmt = stmt.where(SistemaEspacial.ativo.is_(True))
    if tipo_sensor:
        stmt = stmt.where(func.upper(SistemaEspacial.tipo_sensor) == tipo_sensor.strip().upper())
    stmt = stmt.order_by(SistemaEspacial.codigo.asc())

    resultado = await db.execute(stmt)
    sistemas = resultado.scalars().all()
    return [SistemaEspacialOut.model_validate(s) for s in sistemas]
