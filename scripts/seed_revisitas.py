"""CLI idempotente: séries temporais de revisita sintéticas (prefixo REV-) sobre regiões do Brasil.

Uso:
    python -m scripts.seed_revisitas [--dry-run] [--limpar]

Fora do boot automático. Dados 100% sintéticos. Upsert por ``stac_id``.
Em ``S3_STORAGE_MODE=s3`` grava GeoTIFF WGS84 (256x256 RGB uint8, tiled) e miniatura PNG
no bucket COG correto, calculando o SHA-256 sobre os bytes efetivamente gravados.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import struct
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid5

PREFIXO = "REV-"
NAMESPACE_REV = UUID("c09e0000-2026-4000-8000-0000000000e1")
LARGURA = ALTURA = 256
BASE_DATA = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)

POLARIZACOES = {
    "SAR": ["VV", "VH"],
    "OPTICO": ["R", "G", "B", "NIR"],
    "MULTIESPECTRAL": ["B", "G", "R", "RE", "NIR", "SWIR"],
}
SISTEMA_POR_SENSOR = {
    "SAR": "COPE-SAR-X1",
    "OPTICO": "COPE-OPT-BR1",
    "MULTIESPECTRAL": "COPE-MSI-AMZ1",
}
SIGLA_SENSOR = {"SAR": "sar", "OPTICO": "optico", "MULTIESPECTRAL": "msi"}


@dataclass(frozen=True)
class Regiao:
    codigo: str
    nome: str
    bbox: tuple[float, float, float, float]
    cor_base: tuple[int, int, int]
    passo_dias: int
    # (sensor, classificacao)
    revisitas: tuple[tuple[str, str], ...]
    origem_restricao: str


REGIOES: tuple[Regiao, ...] = (
    Regiao("DF", "Distrito Federal (Sintético)", (-48.08, -15.92, -47.72, -15.63), (60, 120, 70), 6,
           (("OPTICO", "ABERTA"), ("SAR", "ABERTA"), ("MULTIESPECTRAL", "RESTRITA"), ("OPTICO", "ABERTA")),
           "Instalação governamental sintética (DEV)"),
    Regiao("AM", "Manaus/AM (Sintético)", (-60.35, -3.28, -59.82, -2.91), (20, 90, 50), 5,
           (("SAR", "ABERTA"), ("MULTIESPECTRAL", "ABERTA"), ("SAR", "RESTRITA")),
           "Área de interesse logístico sintético (DEV)"),
    Regiao("FN", "Fronteira Norte (Sintético)", (-64.20, 4.10, -63.70, 4.55), (110, 100, 60), 7,
           (("SAR", "RESTRITA"), ("OPTICO", "RESTRITA"), ("MULTIESPECTRAL", "ABERTA"), ("SAR", "RESTRITA")),
           "Faixa de fronteira sintética (DEV)"),
    Regiao("RJ", "Litoral/RJ (Sintético)", (-43.30, -23.05, -42.95, -22.85), (40, 100, 150), 4,
           (("OPTICO", "ABERTA"), ("MULTIESPECTRAL", "ABERTA"), ("SAR", "ABERTA"), ("OPTICO", "RESTRITA")),
           "Infraestrutura costeira sintética (DEV)"),
)


# ---------------------------------------------------------------------------
# Geração de GeoTIFF (stdlib) e miniatura
# ---------------------------------------------------------------------------
def _pixels_rgb(regiao: Regiao, sensor: str, indice: int, total: int, stac_id: str) -> bytes:
    """Imagem determinística; muda cor, gradiente e um 'bloco de mudança' entre revisitas."""
    semente = hashlib.sha256(stac_id.encode()).digest()
    r0, g0, b0 = regiao.cor_base
    desloc = indice * (180 // max(1, total))
    bx = 16 + indice * 56
    by = 40 + (indice % 2) * 90
    out = bytearray(LARGURA * ALTURA * 3)
    pos = 0
    for y in range(ALTURA):
        for x in range(LARGURA):
            r = r0 + (x * 80) // LARGURA + desloc
            g = g0 + (y * 80) // ALTURA + (desloc // 2)
            b = b0 + ((x + y) * 40) // (LARGURA + ALTURA) + (indice * 15)
            if bx <= x < bx + 48 and by <= y < by + 48:  # alvo que "se move" entre datas
                r, g, b = 230 - indice * 20, 60 + indice * 40, 40
            if sensor == "SAR":
                s = (r + g + b) // 3 + (semente[(x * 7 + y * 3) % 32] % 24)
                r = g = b = s
            elif sensor == "MULTIESPECTRAL":
                r, g, b = g + 40, b, r  # falso-cor
            out[pos] = r % 256
            out[pos + 1] = g % 256
            out[pos + 2] = b % 256
            pos += 3
    return bytes(out)


def gerar_geotiff_wgs84(bbox: tuple[float, float, float, float], pixels: bytes) -> bytes:
    """GeoTIFF EPSG:4326, 256x256 RGB uint8, tile único 256x256, sem compressão (LE)."""
    min_lon, min_lat, max_lon, max_lat = bbox
    n = 14
    ifd_off = 8
    pos = ifd_off + 2 + n * 12 + 4
    off_bits = pos
    pos += 6 + 2  # 3 SHORT + padding
    off_scale = pos
    pos += 24
    off_tie = pos
    pos += 48
    off_geo = pos
    geokeys = [1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326]
    pos += len(geokeys) * 2
    off_tile = pos
    off_tile += off_tile % 2

    def e(tag: int, typ: int, cnt: int, val: int) -> bytes:
        if typ == 3 and cnt == 1:
            return struct.pack("<HHIHH", tag, typ, cnt, val, 0)
        return struct.pack("<HHII", tag, typ, cnt, val)

    entradas = [
        e(256, 4, 1, LARGURA), e(257, 4, 1, ALTURA), e(258, 3, 3, off_bits), e(259, 3, 1, 1),
        e(262, 3, 1, 2), e(277, 3, 1, 3), e(284, 3, 1, 1), e(322, 4, 1, LARGURA),
        e(323, 4, 1, ALTURA), e(324, 4, 1, off_tile), e(325, 4, 1, len(pixels)),
        e(33550, 12, 3, off_scale), e(33922, 12, 6, off_tie), e(34735, 3, len(geokeys), off_geo),
    ]
    assert len(entradas) == n
    buf = bytearray(b"II*\x00" + struct.pack("<I", ifd_off))
    buf += struct.pack("<H", n) + b"".join(entradas) + struct.pack("<I", 0)
    buf += struct.pack("<HHH", 8, 8, 8) + b"\x00\x00"
    buf += struct.pack("<3d", (max_lon - min_lon) / LARGURA, (max_lat - min_lat) / ALTURA, 0.0)
    buf += struct.pack("<6d", 0.0, 0.0, 0.0, min_lon, max_lat, 0.0)
    buf += struct.pack(f"<{len(geokeys)}H", *geokeys)
    while len(buf) < off_tile:
        buf.append(0)
    buf += pixels
    return bytes(buf)


def _png(stac_id: str) -> bytes:
    from app.services.storage_service import gerar_png_sintetico

    return gerar_png_sintetico(stac_id)


# ---------------------------------------------------------------------------
# Plano de cenas
# ---------------------------------------------------------------------------
def montar_plano(settings: Any) -> list[dict[str, Any]]:
    from app.services.permissions import calcular_envelope_grade_05

    plano: list[dict[str, Any]] = []
    for reg in REGIOES:
        total = len(reg.revisitas)
        for i, (sensor, classif) in enumerate(reg.revisitas):
            seq = i + 1
            stac_id = f"{PREFIXO}{reg.codigo}-{seq:02d}"
            dx = 0.01 * (i % 2)  # pequena variação de enquadramento entre passagens
            bbox = [round(reg.bbox[0] + dx, 4), reg.bbox[1], round(reg.bbox[2] + dx, 4), reg.bbox[3]]
            bbox_05, _ = calcular_envelope_grade_05(bbox)
            restrita = classif == "RESTRITA"
            bucket = settings.S3_BUCKET_COG_RESTRITA if restrita else settings.S3_BUCKET_COG_ABERTA
            data = BASE_DATA - timedelta(days=reg.passo_dias * (total - 1 - i))
            pix = _pixels_rgb(reg, sensor, i, total, stac_id)
            tif = gerar_geotiff_wgs84(tuple(bbox), pix)  # type: ignore[arg-type]
            png = _png(stac_id)
            slug = f"{reg.codigo.lower()}_{seq:02d}"
            plano.append({
                "id": uuid5(NAMESPACE_REV, stac_id),
                "stac_id": stac_id,
                "sensor": sensor,
                "sistema_codigo": SISTEMA_POR_SENSOR[sensor],
                "data_aquisicao": data,
                "bbox": bbox,
                "bbox_grade_05": bbox_05,
                "classificacao": classif,
                "origem_restricao": reg.origem_restricao if restrita else None,
                "cog_bucket": bucket,
                "cog_key": f"revisitas/{SIGLA_SENSOR[sensor]}/{data:%Y/%m}/rev_{slug}.cog.tif",
                "thumbnail_key": f"revisitas/thumbs/rev_{slug}.png",
                "polarizacoes_disponiveis": POLARIZACOES[sensor],
                "tamanho_estimado_mb": Decimal(str(round(len(tif) / 1_048_576, 2))),
                "metadados_stac": {
                    "regiao": reg.nome, "serie_revisita": reg.codigo,
                    "indice_revisita": seq, "total_revisitas": total, "sintetico": True,
                },
                "referencia_bruta_zona3": f"zona3://bruto/sintetico/rev_{slug}.tar",
                "file_checksum_sha256": hashlib.sha256(tif).hexdigest(),
                "_tif": tif,
                "_png": png,
            })
    return plano


# ---------------------------------------------------------------------------
# Storage (opção A: reutiliza o helper de cliente do Boto3S3StorageBackend)
# ---------------------------------------------------------------------------
def _cliente_storage(settings: Any, role: Any) -> tuple[Any, str]:
    from app.services.storage_service import Boto3S3StorageBackend

    backend = _backend_cache.setdefault("b", Boto3S3StorageBackend(settings))
    return backend._obter_client(role)  # noqa: SLF001 - reuso deliberado (sem alterar storage_service)


_backend_cache: dict[str, Any] = {}


def _role_para(classif: str, bucket: str, settings: Any) -> Any:
    from app.services.storage_service import validar_segregacao_bucket

    return validar_segregacao_bucket(classif, bucket, settings)


def gravar_objetos(settings: Any, item: dict[str, Any]) -> None:
    role = _role_para(item["classificacao"], item["cog_bucket"], settings)
    client, bucket = _cliente_storage(settings, role)
    client.put_object(Bucket=bucket, Key=item["cog_key"], Body=item["_tif"], ContentType="image/tiff")
    client.put_object(Bucket=bucket, Key=item["thumbnail_key"], Body=item["_png"], ContentType="image/png")
    # Checksum real sobre os bytes efetivamente gravados (releitura).
    lido = client.get_object(Bucket=bucket, Key=item["cog_key"])["Body"].read()
    item["file_checksum_sha256"] = hashlib.sha256(lido).hexdigest()


def remover_objetos(settings: Any, classif: str, bucket_nome: str, chaves: list[str | None]) -> None:
    role = _role_para(classif, bucket_nome, settings)
    client, bucket = _cliente_storage(settings, role)
    for chave in chaves:
        if chave and chave.startswith("revisitas/"):  # trava extra: só prefixo de revisitas
            client.delete_object(Bucket=bucket, Key=chave)


# ---------------------------------------------------------------------------
# Banco
# ---------------------------------------------------------------------------
async def aplicar_upsert(plano: list[dict[str, Any]], settings: Any) -> tuple[int, int]:
    from geoalchemy2.shape import from_shape
    from shapely.geometry import box
    from sqlalchemy import select

    from app.core.database import AsyncSessionLocal
    from app.models.cena_stac import CenaStac
    from app.models.sistema_espacial import SistemaEspacial

    criadas = atualizadas = 0
    async with AsyncSessionLocal() as db:
        codigos = {i["sistema_codigo"] for i in plano}
        res = await db.execute(select(SistemaEspacial).where(SistemaEspacial.codigo.in_(codigos)))
        sistemas = {s.codigo: s for s in res.scalars()}
        faltando = codigos - sistemas.keys()
        if faltando:
            raise SystemExit(
                f"Sistemas espaciais ausentes no banco: {sorted(faltando)}. Execute o seed base antes."
            )
        for item in plano:
            if settings.S3_STORAGE_MODE == "s3":
                gravar_objetos(settings, item)
            campos = {
                k: v for k, v in item.items()
                if not k.startswith("_") and k not in {"sensor", "sistema_codigo", "id"}
            }
            campos["sistema_espacial_id"] = sistemas[item["sistema_codigo"]].id
            campos["geometria"] = from_shape(box(*item["bbox"]), srid=4326)
            campos["envelope_grade_05"] = from_shape(box(*item["bbox_grade_05"]), srid=4326)
            existente = (
                await db.execute(select(CenaStac).where(CenaStac.stac_id == item["stac_id"]))
            ).scalar_one_or_none()
            if existente is None:
                db.add(CenaStac(id=item["id"], **campos))
                criadas += 1
            else:
                bucket_antigo, cls_antiga = existente.cog_bucket, existente.classificacao
                chaves_antigas = [existente.cog_key, existente.thumbnail_key]
                for k, v in campos.items():
                    setattr(existente, k, v)
                atualizadas += 1
                if settings.S3_STORAGE_MODE == "s3" and bucket_antigo != item["cog_bucket"]:
                    remover_objetos(settings, cls_antiga, bucket_antigo, chaves_antigas)
        await db.commit()
    return criadas, atualizadas


async def limpar(settings: Any) -> int:
    """Remove apenas cenas REV-% (e seus objetos). Cenas vinculadas a pedidos/jobs são preservadas."""
    from sqlalchemy import delete, select

    from app.core.database import AsyncSessionLocal
    from app.models.cena_stac import CenaStac
    from app.models.job_entrega import JobEntrega
    from app.models.pedido_imageamento import PedidoImageamento

    padrao = CenaStac.stac_id.like(r"REV-%", escape="\\")
    bloqueadas: list[str] = []
    removidas = 0
    async with AsyncSessionLocal() as db:
        cenas = (await db.execute(select(CenaStac).where(padrao))).scalars().all()
        for c in cenas:
            n_ped = (await db.execute(
                select(PedidoImageamento.id).where(PedidoImageamento.cena_stac_id == c.id).limit(1)
            )).first()
            n_job = (await db.execute(
                select(JobEntrega.id).where(JobEntrega.cena_stac_id == c.id).limit(1)
            )).first()
            if n_ped or n_job:
                motivos = [m for m, v in (("pedidos_imageamento", n_ped), ("jobs_entrega", n_job)) if v]
                bloqueadas.append(f"{c.stac_id} (vínculos em {', '.join(motivos)})")
                continue
            if settings.S3_STORAGE_MODE == "s3":
                remover_objetos(settings, c.classificacao, c.cog_bucket, [c.cog_key, c.thumbnail_key])
            await db.execute(delete(CenaStac).where(CenaStac.id == c.id, padrao))
            removidas += 1
        await db.commit()
    print(f"[limpar] cenas REV- removidas: {removidas}")
    if bloqueadas:
        print("[limpar] PRESERVADAS por vínculos (remova/arquive os registros dependentes antes):")
        for b in bloqueadas:
            print(f"  - {b}")
    return 3 if bloqueadas else 0


# ---------------------------------------------------------------------------
def imprimir_plano(plano: list[dict[str, Any]]) -> None:
    for i in plano:
        print(
            f"{i['stac_id']:<10} {i['sensor']:<14} {i['classificacao']:<8} {i['cog_bucket']:<13} "
            f"{i['data_aquisicao']:%Y-%m-%d} env0.5={i['bbox_grade_05']} sha={i['file_checksum_sha256'][:12]}… "
            f"({len(i['_tif'])} B)"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Semeia séries de revisita sintéticas (REV-*).")
    ap.add_argument("--dry-run", action="store_true", help="Apenas exibe o plano; sem banco nem storage.")
    ap.add_argument("--limpar", action="store_true", help="Remove apenas cenas REV-% e seus objetos.")
    args = ap.parse_args(argv)

    from app.core.config import get_settings

    settings = get_settings()
    if args.limpar:
        if args.dry_run:
            print("[dry-run] --limpar removeria apenas stac_id LIKE 'REV-%' (sem vínculos).")
            return 0
        return asyncio.run(limpar(settings))

    plano = montar_plano(settings)
    print(f"Modo de storage: {settings.S3_STORAGE_MODE} | cenas planejadas: {len(plano)}")
    if args.dry_run:
        imprimir_plano(plano)
        print("[dry-run] nenhuma escrita realizada.")
        return 0
    if settings.S3_STORAGE_MODE != "s3":
        print("AVISO: modo 'mock' — objetos COG não persistem; checksums calculados sobre bytes sintéticos.")
    criadas, atualizadas = asyncio.run(aplicar_upsert(plano, settings))
    print(f"Concluído: {criadas} criadas, {atualizadas} atualizadas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
