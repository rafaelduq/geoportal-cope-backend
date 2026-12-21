"""Schemas de saída para validação e sanitização server-side de AOI."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class FormatoAoiOrigem(StrEnum):
    """Formatos geoespaciais aceitos pelo sanitizador server-side."""

    GEOJSON = "GEOJSON"
    KML = "KML"


class AoiSanitizadaOut(BaseModel):
    """Geometria Polygon canônica WGS84 pronta para busca espacial ou pedido."""

    model_config = ConfigDict(extra="forbid")

    formato_origem: FormatoAoiOrigem
    geometria: dict[str, Any]
    bbox: list[float] = Field(..., min_length=4, max_length=4)
    area_km2_aprox: float = Field(..., gt=0)
    num_vertices: int = Field(..., ge=4)
    avisos_normalizacao: list[str] = Field(default_factory=list)
