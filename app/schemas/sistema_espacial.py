"""Schemas Pydantic para sistemas espaciais cadastrados dinamicamente."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SistemaEspacialCreate(BaseModel):
    """Payload para cadastro dinâmico de um novo sistema espacial no banco."""

    model_config = ConfigDict(extra="forbid")

    codigo: str = Field(..., min_length=2, max_length=64)
    nome: str = Field(..., min_length=2, max_length=150)
    tipo_sensor: str = Field(..., min_length=2, max_length=50)
    operador: str = Field(..., min_length=2, max_length=150)
    polarizacoes_bandas_suportadas: list[str] = Field(default_factory=list)
    resolucao_espacial_m: Decimal = Field(..., gt=0)
    suporta_nova_coleta: bool = True
    conector_chave: str = Field(default="mock", min_length=2, max_length=64)
    parametros_conector: dict[str, Any] = Field(default_factory=dict)
    ativo: bool = True


class SistemaEspacialOut(BaseModel):
    """Representação pública de um sistema espacial ativo/inativo."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    codigo: str
    nome: str
    tipo_sensor: str
    operador: str
    polarizacoes_bandas_suportadas: list[str]
    resolucao_espacial_m: Decimal
    suporta_nova_coleta: bool
    conector_chave: str
    ativo: bool
    criado_em: datetime
