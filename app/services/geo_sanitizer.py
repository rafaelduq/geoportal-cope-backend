"""Sanitizador server-side de AOI (.geojson/.kml) com defesa anti-XXE, XSS e prototype pollution."""

import json
import math
import re
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from fastapi import UploadFile
from shapely.geometry import Polygon, mapping
from shapely.geometry.polygon import orient

from app.core.exceptions import (
    ArquivoGeoInvalidoError,
    ConteudoMaliciosoDetectadoError,
    LimiteUploadExcedidoError,
    RequisicaoInvalidaError,
)
from app.schemas.geometria import AoiSanitizadaOut, FormatoAoiOrigem

MAX_PROFUNDIDADE_JSON = 16
MAX_VERTICES_AOI = 10_000
CHUNK_LEITURA_BYTES = 64 * 1024

CHAVES_PROTOTYPE_POLLUTION = frozenset({"__proto__", "constructor", "prototype"})

PADROES_XSS = (
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"javascript\s*:", re.IGNORECASE),
    re.compile(r"vbscript\s*:", re.IGNORECASE),
    re.compile(r"data\s*:\s*text/html", re.IGNORECASE),
    re.compile(r"<\s*iframe\b", re.IGNORECASE),
    re.compile(r"<\s*svg\b", re.IGNORECASE),
    re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE),
)

PADRAO_XXE_KML = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
PADRAO_ESQUEMA_EXTERNO = re.compile(r"^\s*(https?|file|ftp)\s*://", re.IGNORECASE)

TAGS_KML_EXTERNAS_PROIBIDAS = frozenset({"networklink", "networklinkcontrol", "link", "url"})
TAGS_KML_SCRIPT_PROIBIDAS = frozenset({"script", "iframe", "object", "embed", "svg"})

CRS_WGS84_PERMITIDOS = frozenset(
    {
        "EPSG:4326",
        "URN:OGC:DEF:CRS:EPSG::4326",
        "URN:OGC:DEF:CRS:OGC:1.3:CRS84",
        "CRS84",
    }
)


async def ler_upload_com_limite(arquivo: UploadFile, max_mb: int) -> bytes:
    """Lê UploadFile em stream interrompendo imediatamente acima de max_mb."""
    limite_bytes = max(1, int(max_mb)) * 1024 * 1024
    buffer = bytearray()

    while True:
        bloco = await arquivo.read(CHUNK_LEITURA_BYTES)
        if not bloco:
            break
        buffer.extend(bloco)
        if len(buffer) > limite_bytes:
            raise LimiteUploadExcedidoError(
                f"O arquivo excede o limite máximo permitido de {max_mb} MB."
            )

    if len(buffer) == 0:
        raise ArquivoGeoInvalidoError("O arquivo enviado está vazio.")

    return bytes(buffer)


def detectar_formato_aoi(nome_arquivo: str | None, conteudo: bytes) -> FormatoAoiOrigem:
    """Identifica o formato exigindo coerência entre extensão e assinatura dos bytes."""
    if not conteudo:
        raise ArquivoGeoInvalidoError("O arquivo enviado está vazio.")
    if b"\x00" in conteudo:
        raise ArquivoGeoInvalidoError("O arquivo contém bytes nulos inválidos para texto geoespacial.")

    extensao = Path((nome_arquivo or "").strip()).suffix.lower()
    if extensao not in {".geojson", ".json", ".kml"}:
        raise ArquivoGeoInvalidoError(
            "Formato de arquivo não suportado. Envie um arquivo .geojson ou .kml."
        )

    amostra = conteudo.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not amostra:
        raise ArquivoGeoInvalidoError("O arquivo enviado não possui conteúdo textual válido.")

    if extensao in {".geojson", ".json"}:
        if not amostra.startswith(b"{"):
            raise ArquivoGeoInvalidoError(
                "Assinatura inválida: arquivo GeoJSON deve iniciar com objeto JSON '{'."
            )
        return FormatoAoiOrigem.GEOJSON

    if not amostra.startswith(b"<"):
        raise ArquivoGeoInvalidoError(
            "Assinatura inválida: arquivo KML deve iniciar com marcação XML '<'."
        )
    return FormatoAoiOrigem.KML


def _decodificar_utf8(conteudo: bytes) -> str:
    if b"\x00" in conteudo:
        raise ArquivoGeoInvalidoError("Conteúdo contém bytes nulos inválidos.")
    try:
        return conteudo.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ArquivoGeoInvalidoError("Codificação inválida: envie o arquivo em UTF-8.") from exc


def _verificar_texto_xss(texto: str) -> None:
    for padrao in PADROES_XSS:
        if padrao.search(texto):
            raise ConteudoMaliciosoDetectadoError(
                "Padrão potencialmente malicioso (XSS/script) detectado no arquivo geoespacial.",
                categoria_etir="TENTATIVA_XSS_GEO",
            )


def validar_texto_livre_seguro(texto: str, nome_campo: str = "texto") -> str:
    """Higieniza campo textual livre bloqueando injeções XSS e strings nulas."""
    if "\x00" in texto:
        raise RequisicaoInvalidaError(f"O campo '{nome_campo}' contém bytes nulos inválidos.")
    limpo = texto.strip()
    for padrao in PADROES_XSS:
        if padrao.search(limpo):
            raise ConteudoMaliciosoDetectadoError(
                f"Conteúdo potencialmente malicioso detectado no campo '{nome_campo}'.",
                categoria_etir="TENTATIVA_XSS_TEXTO",
            )
    return limpo


def _verificar_profundidade_e_conteudo(valor: Any, profundidade: int = 0) -> None:
    if profundidade > MAX_PROFUNDIDADE_JSON:
        raise ArquivoGeoInvalidoError(
            f"Estrutura JSON excede a profundidade máxima permitida ({MAX_PROFUNDIDADE_JSON})."
        )
    if isinstance(valor, str):
        _verificar_texto_xss(valor)
    elif isinstance(valor, list):
        for item in valor:
            _verificar_profundidade_e_conteudo(item, profundidade + 1)
    elif isinstance(valor, dict):
        for chave, item in valor.items():
            if not isinstance(chave, str):
                raise ArquivoGeoInvalidoError("Objeto JSON contém chave não textual.")
            if chave.strip().lower() in CHAVES_PROTOTYPE_POLLUTION:
                raise ConteudoMaliciosoDetectadoError(
                    f"Chave proibida '{chave}' detectada (bloqueio de prototype pollution).",
                    categoria_etir="TENTATIVA_PROTOTYPE_POLLUTION",
                )
            _verificar_texto_xss(chave)
            _verificar_profundidade_e_conteudo(item, profundidade + 1)


def _object_pairs_hook_seguro(pares: list[tuple[str, Any]]) -> dict[str, Any]:
    resultado: dict[str, Any] = {}
    for chave, valor in pares:
        if chave.strip().lower() in CHAVES_PROTOTYPE_POLLUTION:
            raise ConteudoMaliciosoDetectadoError(
                f"Chave proibida '{chave}' detectada no JSON (bloqueio de prototype pollution).",
                categoria_etir="TENTATIVA_PROTOTYPE_POLLUTION",
            )
        if chave in resultado:
            raise ArquivoGeoInvalidoError(f"Chave JSON duplicada detectada: '{chave}'.")
        resultado[chave] = valor
    return resultado


def _rejeitar_constante_json(token: str) -> Any:
    raise ArquivoGeoInvalidoError(f"Constante numérica JSON inválida: '{token}'.")


def _validar_crs_wgs84(obj: dict[str, Any]) -> None:
    crs = obj.get("crs")
    if crs is None:
        return
    if not isinstance(crs, dict):
        raise ArquivoGeoInvalidoError("Campo 'crs' inválido no GeoJSON.")
    props = crs.get("properties")
    nome = str(props.get("name", "")).strip().upper() if isinstance(props, dict) else ""
    if nome not in CRS_WGS84_PERMITIDOS:
        raise ArquivoGeoInvalidoError(
            "CRS não suportado. Forneça coordenadas exclusivamente em WGS84 (EPSG:4326)."
        )


def _calcular_area_km2_aprox(poly: Polygon) -> float:
    """Estima área geodésica aproximada em km² para polígonos WGS84."""
    def _area_anel(coords: list[tuple[float, float]]) -> float:
        if len(coords) < 4:
            return 0.0
        lat_media_rad = math.radians(sum(c[1] for c in coords[:-1]) / max(1, len(coords) - 1))
        km_por_grau_lat = 111.32
        km_por_grau_lon = 111.32 * max(0.01, math.cos(lat_media_rad))
        soma = 0.0
        for i in range(len(coords) - 1):
            x1, y1 = coords[i][0] * km_por_grau_lon, coords[i][1] * km_por_grau_lat
            x2, y2 = coords[i + 1][0] * km_por_grau_lon, coords[i + 1][1] * km_por_grau_lat
            soma += (x1 * y2) - (x2 * y1)
        return abs(soma) * 0.5

    area_ext = _area_anel(list(poly.exterior.coords))
    area_buracos = sum(_area_anel(list(interior.coords)) for interior in poly.interiors)
    return round(max(0.0, area_ext - area_buracos), 4)


def _normalizar_posicao(pos: Any, avisos: set[str]) -> tuple[float, float]:
    if not isinstance(pos, (list, tuple)) or len(pos) < 2:
        raise ArquivoGeoInvalidoError("Cada coordenada deve conter pelo menos [longitude, latitude].")
    if len(pos) > 2:
        avisos.add("Eixo Z/altitude removido na normalização para 2D (WGS84).")

    lon_raw, lat_raw = pos[0], pos[1]
    if isinstance(lon_raw, bool) or isinstance(lat_raw, bool):
        raise ArquivoGeoInvalidoError("Coordenadas booleanas não são permitidas.")
    if not isinstance(lon_raw, (int, float)) or not isinstance(lat_raw, (int, float)):
        raise ArquivoGeoInvalidoError("Coordenadas devem ser valores numéricos.")

    lon, lat = float(lon_raw), float(lat_raw)
    if not (math.isfinite(lon) and math.isfinite(lat)):
        raise ArquivoGeoInvalidoError("Coordenadas não finitas (NaN/Infinity) não são permitidas.")
    if lon < -180.0 or lon > 180.0 or lat < -90.0 or lat > 90.0:
        raise ArquivoGeoInvalidoError(
            f"Coordenada fora dos limites WGS84 [-180..180, -90..90]: ({lon}, {lat})."
        )
    return lon, lat


def validar_e_normalizar_aneis(
    aneis_brutos: Any,
    formato_origem: FormatoAoiOrigem,
    avisos_extras: list[str] | None = None,
) -> AoiSanitizadaOut:
    """Valida anéis, topologia Shapely 2 e orienta em sentido anti-horário (RFC 7946)."""
    if not isinstance(aneis_brutos, list) or not aneis_brutos:
        raise ArquivoGeoInvalidoError("Polígono deve conter ao menos um anel exterior de coordenadas.")

    avisos_set: set[str] = set(avisos_extras or [])
    aneis_norm: list[list[tuple[float, float]]] = []
    total_vertices = 0

    for idx, anel in enumerate(aneis_brutos):
        if not isinstance(anel, list) or len(anel) < 4:
            raise ArquivoGeoInvalidoError(
                f"O anel {idx} é inválido: um anel linear fechado exige ao menos 4 posições."
            )
        total_vertices += len(anel)
        if total_vertices > MAX_VERTICES_AOI:
            raise ArquivoGeoInvalidoError(
                f"O polígono excede o limite máximo de {MAX_VERTICES_AOI} vértices."
            )
        coords_2d = [_normalizar_posicao(pos, avisos_set) for pos in anel]
        if coords_2d[0] != coords_2d[-1]:
            raise ArquivoGeoInvalidoError(
                f"O anel {idx} não está fechado: o primeiro e o último vértice devem coincidir."
            )
        aneis_norm.append(coords_2d)

    exterior = aneis_norm[0]
    interiores = aneis_norm[1:]
    try:
        poly = Polygon(exterior, interiores)
    except Exception as exc:
        raise ArquivoGeoInvalidoError("Não foi possível construir um polígono válido.") from exc

    if poly.is_empty:
        raise ArquivoGeoInvalidoError("A geometria resultante está vazia.")
    if not poly.is_valid:
        raise ArquivoGeoInvalidoError(
            "Geometria topologicamente inválida (verifique auto-interseções ou anéis degenerados)."
        )
    if poly.area <= 1e-10:
        raise ArquivoGeoInvalidoError("A área da AOI deve ser estritamente positiva.")

    poly_ccw = orient(poly, sign=1.0)
    if list(poly_ccw.exterior.coords) != list(poly.exterior.coords):
        avisos_set.add("Orientação dos anéis normalizada para o padrão RFC 7946 (CCW).")

    geojson_limpo = mapping(poly_ccw)
    # Garante listas puras (sem tuplas) na serialização
    geojson_limpo["coordinates"] = [
        [[float(x), float(y)] for x, y in anel] for anel in geojson_limpo["coordinates"]
    ]
    bbox = [float(v) for v in poly_ccw.bounds]
    area_km2 = _calcular_area_km2_aprox(poly_ccw)
    if area_km2 <= 0:
        raise ArquivoGeoInvalidoError("A área aproximada da AOI deve ser maior que zero.")

    num_vertices = len(poly_ccw.exterior.coords) + sum(
        len(interior.coords) for interior in poly_ccw.interiors
    )
    return AoiSanitizadaOut(
        formato_origem=formato_origem,
        geometria=geojson_limpo,
        bbox=bbox,
        area_km2_aprox=area_km2,
        num_vertices=num_vertices,
        avisos_normalizacao=sorted(avisos_set),
    )


def _extrair_aneis_geojson(obj: dict[str, Any]) -> tuple[list[Any], list[str]]:
    avisos: list[str] = []
    tipo = obj.get("type")

    if tipo == "FeatureCollection":
        features = obj.get("features")
        if not isinstance(features, list) or len(features) != 1:
            raise ArquivoGeoInvalidoError(
                "FeatureCollection deve conter exatamente 1 Feature do tipo Polygon."
            )
        if not isinstance(features[0], dict):
            raise ArquivoGeoInvalidoError("Feature inválida dentro da FeatureCollection.")
        _validar_crs_wgs84(features[0])
        if features[0].get("properties"):
            avisos.append("Atributos 'properties' do upload foram descartados na sanitização.")
        return _extrair_aneis_geojson(features[0])

    if tipo == "Feature":
        geom = obj.get("geometry")
        if not isinstance(geom, dict):
            raise ArquivoGeoInvalidoError("Feature sem objeto 'geometry' válido.")
        if obj.get("properties"):
            avisos.append("Atributos 'properties' do upload foram descartados na sanitização.")
        _validar_crs_wgs84(geom)
        aneis, sub_avisos = _extrair_aneis_geojson(geom)
        avisos.extend(sub_avisos)
        return aneis, avisos

    if tipo == "Polygon":
        return obj.get("coordinates"), avisos

    if tipo == "MultiPolygon":
        partes = obj.get("coordinates")
        if not isinstance(partes, list) or len(partes) != 1:
            raise ArquivoGeoInvalidoError(
                "MultiPolygon com múltiplas partes não é suportado. Envie um único Polygon."
            )
        avisos.append("MultiPolygon de parte única convertido para Polygon.")
        return partes[0], avisos

    raise ArquivoGeoInvalidoError(
        f"Tipo de geometria GeoJSON não suportado: '{tipo}'. Envie um único Polygon."
    )


def sanitizar_objeto_geojson(obj: Any) -> AoiSanitizadaOut:
    """Sanitiza e valida um objeto GeoJSON já decodificado em memória."""
    if not isinstance(obj, dict):
        raise ArquivoGeoInvalidoError("O GeoJSON deve ser um objeto JSON na raiz.")
    _verificar_profundidade_e_conteudo(obj)
    _validar_crs_wgs84(obj)
    aneis, avisos = _extrair_aneis_geojson(obj)
    return validar_e_normalizar_aneis(aneis, FormatoAoiOrigem.GEOJSON, avisos_extras=avisos)


def sanitizar_bytes_geojson(conteudo: bytes) -> AoiSanitizadaOut:
    """Decodifica, audita e valida bytes de arquivo .geojson/.json."""
    texto = _decodificar_utf8(conteudo)
    try:
        obj = json.loads(
            texto,
            object_pairs_hook=_object_pairs_hook_seguro,
            parse_constant=_rejeitar_constante_json,
        )
    except (ConteudoMaliciosoDetectadoError, ArquivoGeoInvalidoError):
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ArquivoGeoInvalidoError("JSON inválido ou malformado no arquivo GeoJSON.") from exc

    return sanitizar_objeto_geojson(obj)


def _nome_local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parsear_coordinates_kml(texto: str) -> list[list[float]]:
    tokens = (texto or "").strip().split()
    if not tokens:
        raise ArquivoGeoInvalidoError("Elemento <coordinates> do KML está vazio.")
    resultado: list[list[float]] = []
    for token in tokens:
        partes = token.split(",")
        if len(partes) < 2 or len(partes) > 3:
            raise ArquivoGeoInvalidoError(f"Coordenada KML inválida: '{token}'.")
        try:
            valores = [float(p) for p in partes]
        except ValueError as exc:
            raise ArquivoGeoInvalidoError(f"Coordenada KML não numérica: '{token}'.") from exc
        resultado.append(valores)
    return resultado


def sanitizar_bytes_kml(conteudo: bytes) -> AoiSanitizadaOut:
    """Sanitiza e valida bytes KML contra XXE, NetworkLink/SSRF e XSS."""
    texto = _decodificar_utf8(conteudo)

    if PADRAO_XXE_KML.search(texto):
        raise ConteudoMaliciosoDetectadoError(
            "Declaração DTD/ENTITY detectada no KML (bloqueio anti-XXE).",
            categoria_etir="TENTATIVA_XXE_KML",
        )

    try:
        raiz = DefusedET.fromstring(
            texto,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        raise ConteudoMaliciosoDetectadoError(
            "Entidade XML externa ou DTD proibida detectada no KML (bloqueio anti-XXE).",
            categoria_etir="TENTATIVA_XXE_KML",
        ) from exc
    except Exception as exc:
        raise ArquivoGeoInvalidoError("XML/KML malformado ou inválido.") from exc

    if _nome_local_tag(raiz.tag) != "kml":
        raise ArquivoGeoInvalidoError("Documento KML inválido: elemento raiz deve ser <kml>.")

    poligonos = []
    for elem in raiz.iter():
        tag_local = _nome_local_tag(elem.tag)
        if tag_local in TAGS_KML_EXTERNAS_PROIBIDAS:
            raise ConteudoMaliciosoDetectadoError(
                f"Tag KML externa proibida '<{tag_local}>' detectada (bloqueio anti-SSRF).",
                categoria_etir="TENTATIVA_SSRF_KML_EXTERNO",
            )
        if tag_local in TAGS_KML_SCRIPT_PROIBIDAS:
            raise ConteudoMaliciosoDetectadoError(
                f"Tag proibida '<{tag_local}>' detectada no KML (bloqueio anti-XSS).",
                categoria_etir="TENTATIVA_XSS_GEO",
            )
        for attr_nome, attr_valor in elem.attrib.items():
            nome_limpo = _nome_local_tag(attr_nome)
            if nome_limpo.startswith("on"):
                raise ConteudoMaliciosoDetectadoError(
                    f"Atributo de evento proibido '{attr_nome}' detectado no KML.",
                    categoria_etir="TENTATIVA_XSS_GEO",
                )
            _verificar_texto_xss(str(attr_valor))
        if elem.text:
            if tag_local == "href" and PADRAO_ESQUEMA_EXTERNO.search(elem.text):
                raise ConteudoMaliciosoDetectadoError(
                    "Referência externa em <href> bloqueada no KML (bloqueio anti-SSRF).",
                    categoria_etir="TENTATIVA_SSRF_KML_EXTERNO",
                )
            _verificar_texto_xss(elem.text)
        if tag_local == "polygon":
            poligonos.append(elem)

    if len(poligonos) != 1:
        raise ArquivoGeoInvalidoError(
            "O arquivo KML deve conter exatamente 1 elemento <Polygon>."
        )

    poligono_elem = poligonos[0]
    outer_coords = None
    inner_coords_list: list[list[list[float]]] = []

    for filho in poligono_elem:
        nome_filho = _nome_local_tag(filho.tag)
        if nome_filho == "outerboundaryis":
            for sub in filho.iter():
                if _nome_local_tag(sub.tag) == "coordinates":
                    if outer_coords is not None:
                        raise ArquivoGeoInvalidoError("O <Polygon> KML contém múltiplos anéis exteriores.")
                    outer_coords = _parsear_coordinates_kml(sub.text or "")
        elif nome_filho == "innerboundaryis":
            for sub in filho.iter():
                if _nome_local_tag(sub.tag) == "coordinates":
                    inner_coords_list.append(_parsear_coordinates_kml(sub.text or ""))

    if outer_coords is None:
        raise ArquivoGeoInvalidoError("O <Polygon> KML não possui <outerBoundaryIs>/<coordinates>.")

    aneis = [outer_coords, *inner_coords_list]
    return validar_e_normalizar_aneis(aneis, FormatoAoiOrigem.KML)


def sanitizar_bytes_aoi(nome_arquivo: str | None, conteudo: bytes) -> AoiSanitizadaOut:
    """Detecta o formato (.geojson ou .kml) e executa sanitização server-side completa."""
    formato = detectar_formato_aoi(nome_arquivo, conteudo)
    if formato == FormatoAoiOrigem.GEOJSON:
        return sanitizar_bytes_geojson(conteudo)
    return sanitizar_bytes_kml(conteudo)
