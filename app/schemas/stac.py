"""Schemas STAC (busca espacial multifacetada e coleções dinâmicas)."""

import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.exceptions import RequisicaoInvalidaError
from app.models.cena_stac import ClassificacaoCena
from app.schemas.cena_stac import CenaProjetadaOut
from app.services.geo_sanitizer import sanitizar_objeto_geojson


def _parsear_timestamp_iso(texto: str) -> datetime:
    valor = texto.strip()
    if valor.endswith("Z"):
        valor = valor[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError as exc:
        raise RequisicaoInvalidaError(f"Timestamp ISO-8601/RFC 3339 inválido: '{texto}'.") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parsear_intervalo_datetime_stac(valor: str) -> tuple[datetime | None, datetime | None]:
    """Interpreta parâmetro STAC 'datetime' (ex.: inicio/fim, ../fim, inicio/.. ou pontual)."""
    bruto = valor.strip()
    if not bruto:
        return None, None
    if "/" not in bruto:
        dt = _parsear_timestamp_iso(bruto)
        return dt, dt
    partes = bruto.split("/")
    if len(partes) != 2:
        raise RequisicaoInvalidaError(
            "Intervalo 'datetime' inválido. Utilize o formato RFC 3339 'inicio/fim'."
        )
    ini_str, fim_str = partes[0].strip(), partes[1].strip()
    dt_ini = None if ini_str in {"", ".."} else _parsear_timestamp_iso(ini_str)
    dt_fim = None if fim_str in {"", ".."} else _parsear_timestamp_iso(fim_str)
    return dt_ini, dt_fim


class StacSearchIn(BaseModel):
    """Payload de busca espacial e multifacetada em POST /api/v1/stac/search."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    intersects: dict[str, Any] | None = None
    collections: list[str] | None = None
    sistemas_codigos: list[str] | None = None
    tipos_sensor: list[str] | None = None
    polarizacoes: list[str] | None = None
    classificacao: ClassificacaoCena | None = None
    intervalo_datetime: str | None = Field(default=None, alias="datetime")
    data_inicio: datetime | None = None
    data_fim: datetime | None = None
    nuvens_max_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    ids: list[UUID] | None = None
    stac_ids: list[str] | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @field_validator("bbox")
    @classmethod
    def validar_bbox(cls, valor: list[float] | None) -> list[float] | None:
        if valor is None:
            return None
        min_lon, min_lat, max_lon, max_lat = valor
        if not all(math.isfinite(c) for c in valor):
            raise RequisicaoInvalidaError("Parâmetro bbox contém coordenadas não finitas.")
        if min_lon > max_lon or min_lat > max_lat:
            raise RequisicaoInvalidaError("Parâmetro bbox inválido: mínimos maiores que máximos.")
        if min_lon < -180.0 or max_lon > 180.0 or min_lat < -90.0 or max_lat > 90.0:
            raise RequisicaoInvalidaError("Parâmetro bbox fora dos limites geográficos WGS84.")
        return valor

    @field_validator("intersects")
    @classmethod
    def validar_intersects(cls, valor: dict[str, Any] | None) -> dict[str, Any] | None:
        if valor is None:
            return None
        aoi = sanitizar_objeto_geojson(valor)
        return aoi.geometria

    @model_validator(mode="after")
    def validar_consistencia(self) -> "StacSearchIn":
        if self.bbox is not None and self.intersects is not None:
            raise RequisicaoInvalidaError(
                "Informe apenas 'bbox' ou 'intersects' por busca, nunca ambos simultaneamente."
            )
        if self.intervalo_datetime:
            ini, fim = parsear_intervalo_datetime_stac(self.intervalo_datetime)
            if self.data_inicio is None:
                self.data_inicio = ini
            if self.data_fim is None:
                self.data_fim = fim
        if self.data_inicio is not None and self.data_fim is not None:
            if self.data_inicio > self.data_fim:
                raise RequisicaoInvalidaError(
                    "Intervalo temporal inválido: data_inicio não pode ser posterior a data_fim."
                )
        return self

    def obter_sistemas_normalizados(self) -> list[str]:
        brutos = [*(self.collections or []), *(self.sistemas_codigos or [])]
        return sorted({item.strip().upper() for item in brutos if item and item.strip()})

    def obter_tipos_sensor_normalizados(self) -> list[str]:
        return sorted({item.strip().upper() for item in (self.tipos_sensor or []) if item and item.strip()})

    def obter_polarizacoes_normalizadas(self) -> list[str]:
        return sorted({item.strip().upper() for item in (self.polarizacoes or []) if item and item.strip()})

    def obter_stac_ids_normalizados(self) -> list[str]:
        return sorted({item.strip() for item in (self.stac_ids or []) if item and item.strip()})


class StacSearchContextOut(BaseModel):
    """Metadados de paginação compatíveis com extensão STAC Context."""

    model_config = ConfigDict(extra="forbid")

    returned: int
    matched: int
    limit: int
    offset: int


class StacSearchOut(BaseModel):
    """Envelope de resposta da busca STAC com itens discriminados."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    context: StacSearchContextOut
    itens: list[CenaProjetadaOut]


class StacCollectionOut(BaseModel):
    """Coleção STAC gerada dinamicamente a partir da tabela sistemas_espaciais."""

    model_config = ConfigDict(extra="forbid")

    id: str
    sistema_espacial_id: UUID
    titulo: str
    tipo_sensor: str
    operador: str
    resolucao_espacial_m: Decimal
    polarizacoes_bandas_suportadas: list[str]
    suporta_nova_coleta: bool
    ativo: bool
    quantidade_cenas_visiveis: int
