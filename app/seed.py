"""Seed idempotente com dados 100% sintéticos (território brasileiro) para DEV/homologação."""

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid5

from geoalchemy2.shape import from_shape
from shapely.geometry import box
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import (
    EscopoDescobertaRestrita,
    PerfilUsuario,
    StatusConta,
    Usuario,
)
from app.services.permissions import calcular_envelope_grade_05

NAMESPACE_SEED = UUID("c09e0000-2026-4000-8000-000000000001")


def _uuid_sintetico(chave: str) -> UUID:
    return uuid5(NAMESPACE_SEED, chave)


def _sha256_sintetico(chave: str) -> str:
    return hashlib.sha256(f"sintetico-cope|{chave}".encode("utf-8")).hexdigest()


async def executar_seed(db: AsyncSession) -> None:
    """Popula sistemas, cenas, usuários e pedidos sintéticos de forma idempotente."""
    settings = get_settings()
    agora = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)

    # 1. Sistemas espaciais dinâmicos
    dados_sistemas = [
        {
            "id": _uuid_sintetico("sistema:COPE-SAR-X1"),
            "codigo": "COPE-SAR-X1",
            "nome": "Missão SAR Sintética X1",
            "tipo_sensor": "SAR",
            "operador": "COPE-DEV (Sintético)",
            "polarizacoes_bandas_suportadas": ["VV", "VH", "HH", "HV"],
            "resolucao_espacial_m": Decimal("1.50"),
            "suporta_nova_coleta": True,
            "conector_chave": "mock",
        },
        {
            "id": _uuid_sintetico("sistema:COPE-OPT-BR1"),
            "codigo": "COPE-OPT-BR1",
            "nome": "Missão Óptica Sintética BR1",
            "tipo_sensor": "OPTICO",
            "operador": "COPE-DEV (Sintético)",
            "polarizacoes_bandas_suportadas": ["B", "G", "R", "NIR"],
            "resolucao_espacial_m": Decimal("2.00"),
            "suporta_nova_coleta": True,
            "conector_chave": "mock",
        },
        {
            "id": _uuid_sintetico("sistema:COPE-MSI-AMZ1"),
            "codigo": "COPE-MSI-AMZ1",
            "nome": "Missão Multiespectral Amazônia Sintética",
            "tipo_sensor": "MULTIESPECTRAL",
            "operador": "COPE-DEV (Sintético)",
            "polarizacoes_bandas_suportadas": ["B", "G", "R", "RE", "NIR", "SWIR"],
            "resolucao_espacial_m": Decimal("10.00"),
            "suporta_nova_coleta": True,
            "conector_chave": "mock",
        },
    ]

    mapa_sistemas: dict[str, SistemaEspacial] = {}
    for item in dados_sistemas:
        existente = (
            await db.execute(select(SistemaEspacial).where(SistemaEspacial.codigo == item["codigo"]))
        ).scalar_one_or_none()
        if existente is None:
            existente = SistemaEspacial(**item, parametros_conector={"modo": "sintetico"}, ativo=True)
            db.add(existente)
            await db.flush()
        mapa_sistemas[item["codigo"]] = existente

    # 2. Cenas sintéticas no território brasileiro (ABERTA e RESTRITA em buckets segregados)
    id_cena_restrita_norte = _uuid_sintetico("cena:RESTRITA-FRONTEIRA-NORTE-01")
    dados_cenas = [
        {
            "id": _uuid_sintetico("cena:ABERTA-BRASILIA-01"),
            "stac_id": "SINTETICO-BR-DF-001",
            "sistema_espacial_id": mapa_sistemas["COPE-OPT-BR1"].id,
            "data_aquisicao": agora - timedelta(days=12),
            "bbox": [-48.08, -15.92, -47.72, -15.63],
            "classificacao": ClassificacaoCena.ABERTA.value,
            "origem_restricao": None,
            "cog_bucket": settings.S3_BUCKET_COG_ABERTA,
            "cog_key": "optico/2026/11/sintetico_br_df_001.cog.tif",
            "thumbnail_key": "thumbs/sintetico_br_df_001.png",
            "polarizacoes_disponiveis": ["R", "G", "B", "NIR"],
            "tamanho_estimado_mb": Decimal("142.30"),
            "metadados_stac": {"regiao": "Distrito Federal (Sintético)", "nuvens_pct": 8.2},
            "referencia_bruta_zona3": "zona3://bruto/sintetico/br_df_001.tar",
        },
        {
            "id": _uuid_sintetico("cena:ABERTA-AMAZONIA-01"),
            "stac_id": "SINTETICO-BR-AM-002",
            "sistema_espacial_id": mapa_sistemas["COPE-SAR-X1"].id,
            "data_aquisicao": agora - timedelta(days=7),
            "bbox": [-60.35, -3.28, -59.82, -2.91],
            "classificacao": ClassificacaoCena.ABERTA.value,
            "origem_restricao": None,
            "cog_bucket": settings.S3_BUCKET_COG_ABERTA,
            "cog_key": "sar/2026/11/sintetico_br_am_002.cog.tif",
            "thumbnail_key": "thumbs/sintetico_br_am_002.png",
            "polarizacoes_disponiveis": ["VV", "VH"],
            "tamanho_estimado_mb": Decimal("210.80"),
            "metadados_stac": {"regiao": "Amazônia Central (Sintético)", "orbita": "ascendente"},
            "referencia_bruta_zona3": "zona3://bruto/sintetico/br_am_002.safe",
        },
        {
            "id": id_cena_restrita_norte,
            "stac_id": "SINTETICO-BR-FN-R01",
            "sistema_espacial_id": mapa_sistemas["COPE-SAR-X1"].id,
            "data_aquisicao": agora - timedelta(days=5),
            "bbox": [-61.34, 2.13, -61.08, 2.38],
            "classificacao": ClassificacaoCena.RESTRITA.value,
            "origem_restricao": "DEMANDA_OPERACIONAL_SINTETICA_01",
            "cog_bucket": settings.S3_BUCKET_COG_RESTRITA,
            "cog_key": "sar/2026/11/sintetico_br_fn_r01.cog.tif",
            "thumbnail_key": "thumbs/restrita/sintetico_br_fn_r01.png",
            "polarizacoes_disponiveis": ["HH", "HV", "VV", "VH"],
            "tamanho_estimado_mb": Decimal("328.45"),
            "metadados_stac": {"regiao": "Fronteira Norte (Sintético)", "orbita": "descendente"},
            "referencia_bruta_zona3": "zona3://bruto/restrito/sintetico_fn_r01.safe",
        },
        {
            "id": _uuid_sintetico("cena:RESTRITA-ATLANTICO-SUL-02"),
            "stac_id": "SINTETICO-BR-AS-R02",
            "sistema_espacial_id": mapa_sistemas["COPE-MSI-AMZ1"].id,
            "data_aquisicao": agora - timedelta(days=2),
            "bbox": [-43.39, -23.18, -43.12, -22.91],
            "classificacao": ClassificacaoCena.RESTRITA.value,
            "origem_restricao": "DEMANDA_OPERACIONAL_SINTETICA_02",
            "cog_bucket": settings.S3_BUCKET_COG_RESTRITA,
            "cog_key": "msi/2026/11/sintetico_br_as_r02.cog.tif",
            "thumbnail_key": "thumbs/restrita/sintetico_br_as_r02.png",
            "polarizacoes_disponiveis": ["R", "G", "B", "NIR", "SWIR"],
            "tamanho_estimado_mb": Decimal("195.00"),
            "metadados_stac": {"regiao": "Atlântico Sul (Sintético)", "nuvens_pct": 14.5},
            "referencia_bruta_zona3": "zona3://bruto/restrito/sintetico_as_r02.tar",
        },
    ]

    mapa_cenas: dict[str, CenaStac] = {}
    for item in dados_cenas:
        existente = (
            await db.execute(select(CenaStac).where(CenaStac.stac_id == item["stac_id"]))
        ).scalar_one_or_none()
        if existente is None:
            bbox_real = item["bbox"]
            bbox_05, _ = calcular_envelope_grade_05(bbox_real)
            existente = CenaStac(
                **item,
                geometria=from_shape(box(*bbox_real), srid=4326),
                bbox_grade_05=bbox_05,
                envelope_grade_05=from_shape(box(*bbox_05), srid=4326),
                file_checksum_sha256=_sha256_sintetico(item["stac_id"]),
            )
            db.add(existente)
            await db.flush()
        mapa_cenas[item["stac_id"]] = existente

    # 3. Personas DEV sintéticas (apenas os 3 perfis: SOLICITANTE, ENGENHEIRO_COPE, ADMIN)
    dados_usuarios = [
        {
            "id": _uuid_sintetico("user:solicitante.silencioso"),
            "email": "solicitante.silencioso@sintetico.cope.gov.br",
            "nome": "Solicitante Silencioso (DEV)",
            "organizacao": "Unidade Demandante Alpha (Sintético)",
            "perfil": PerfilUsuario.SOLICITANTE.value,
            "status_conta": StatusConta.ATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.SILENCIOSO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
        {
            "id": _uuid_sintetico("user:solicitante.descoberta"),
            "email": "solicitante.descoberta@sintetico.cope.gov.br",
            "nome": "Solicitante Descoberta 0,5° (DEV)",
            "organizacao": "Unidade Demandante Beta (Sintético)",
            "perfil": PerfilUsuario.SOLICITANTE.value,
            "status_conta": StatusConta.ATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
        {
            "id": _uuid_sintetico("user:solicitante.autorizado"),
            "email": "solicitante.autorizado@sintetico.cope.gov.br",
            "nome": "Solicitante Autorizado Nominal (DEV)",
            "organizacao": "Unidade Demandante Gama (Sintético)",
            "perfil": PerfilUsuario.SOLICITANTE.value,
            "status_conta": StatusConta.ATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.SILENCIOSO.value,
            "cenas_restritas_autorizadas_ids": [id_cena_restrita_norte],
        },
        {
            "id": _uuid_sintetico("user:engenheiro.cope"),
            "email": "engenheiro.cope@sintetico.cope.gov.br",
            "nome": "Engenheiro COPE (DEV)",
            "organizacao": "COPE - Engenharia de Missão (Sintético)",
            "perfil": PerfilUsuario.ENGENHEIRO_COPE.value,
            "status_conta": StatusConta.ATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
        {
            "id": _uuid_sintetico("user:admin.sistema"),
            "email": "admin.sistema@sintetico.cope.gov.br",
            "nome": "Administrador de Plataforma (DEV)",
            "organizacao": "TI / Governança Geoportal (Sintético)",
            "perfil": PerfilUsuario.ADMIN.value,
            "status_conta": StatusConta.ATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
        {
            "id": _uuid_sintetico("user:usuario.inativo"),
            "email": "usuario.inativo@sintetico.cope.gov.br",
            "nome": "Usuário Inativo (DEV)",
            "organizacao": "Unidade Desligada (Sintético)",
            "perfil": PerfilUsuario.SOLICITANTE.value,
            "status_conta": StatusConta.INATIVA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.SILENCIOSO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
        {
            "id": _uuid_sintetico("user:usuario.bloqueado"),
            "email": "usuario.bloqueado@sintetico.cope.gov.br",
            "nome": "Usuário Bloqueado (DEV)",
            "organizacao": "Unidade Suspensa (Sintético)",
            "perfil": PerfilUsuario.SOLICITANTE.value,
            "status_conta": StatusConta.BLOQUEADA.value,
            "escopo_descoberta_restrita": EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
            "cenas_restritas_autorizadas_ids": [],
        },
    ]

    mapa_usuarios: dict[str, Usuario] = {}
    for item in dados_usuarios:
        existente = (
            await db.execute(select(Usuario).where(Usuario.email == item["email"]))
        ).scalar_one_or_none()
        if existente is None:
            existente = Usuario(**item)
            db.add(existente)
            await db.flush()
        mapa_usuarios[item["email"]] = existente

    # 4. Pedidos sintéticos alinhados aos 7 status do frontend
    engenheiro = mapa_usuarios["engenheiro.cope@sintetico.cope.gov.br"]
    solicitante_sil = mapa_usuarios["solicitante.silencioso@sintetico.cope.gov.br"]
    solicitante_desc = mapa_usuarios["solicitante.descoberta@sintetico.cope.gov.br"]

    dados_pedidos = [
        (
            "COPE-2026-000001",
            solicitante_sil,
            None,
            mapa_sistemas["COPE-SAR-X1"].id,
            None,
            ModalidadePedido.NOVA_COLETA,
            StatusPedido.SOLICITADO,
            PrioridadePedido.MEDIA,
            False,
            "Solicitação sintética de nova coleta sobre área do Cerrado.",
        ),
        (
            "COPE-2026-000002",
            solicitante_sil,
            engenheiro,
            mapa_sistemas["COPE-SAR-X1"].id,
            None,
            ModalidadePedido.NOVA_COLETA,
            StatusPedido.TRIAGEM,
            PrioridadePedido.ALTA,
            True,
            "Triagem sintética com acervo restrito oculto ao solicitante silencioso.",
        ),
        (
            "COPE-2026-000003",
            solicitante_desc,
            engenheiro,
            mapa_sistemas["COPE-MSI-AMZ1"].id,
            mapa_cenas["SINTETICO-BR-AS-R02"].id,
            ModalidadePedido.LIBERACAO_ACESSO,
            StatusPedido.AGUARDANDO_LIBERACAO,
            PrioridadePedido.CRITICA,
            False,
            "Liberação sintética de cena descoberta na grade de 0,5°.",
        ),
        (
            "COPE-2026-000004",
            solicitante_sil,
            engenheiro,
            mapa_sistemas["COPE-OPT-BR1"].id,
            mapa_cenas["SINTETICO-BR-DF-001"].id,
            ModalidadePedido.ATENDIMENTO_ACERVO,
            StatusPedido.APROVADO,
            PrioridadePedido.MEDIA,
            False,
            "Atendimento sintético aprovado a partir de acervo aberto.",
        ),
        (
            "COPE-2026-000005",
            solicitante_desc,
            engenheiro,
            mapa_sistemas["COPE-SAR-X1"].id,
            None,
            ModalidadePedido.NOVA_COLETA,
            StatusPedido.EM_COLETA,
            PrioridadePedido.ALTA,
            False,
            "Nova coleta sintética agendada e em processamento.",
        ),
        (
            "COPE-2026-000006",
            solicitante_sil,
            engenheiro,
            mapa_sistemas["COPE-OPT-BR1"].id,
            mapa_cenas["SINTETICO-BR-AM-002"].id,
            ModalidadePedido.ATENDIMENTO_ACERVO,
            StatusPedido.ENTREGUE,
            PrioridadePedido.BAIXA,
            False,
            "Entrega sintética concluída via staging-deliveries.",
        ),
        (
            "COPE-2026-000007",
            solicitante_desc,
            engenheiro,
            mapa_sistemas["COPE-SAR-X1"].id,
            None,
            ModalidadePedido.NOVA_COLETA,
            StatusPedido.REJEITADO,
            PrioridadePedido.MEDIA,
            False,
            "Solicitação sintética rejeitada por ausência de justificativa operacional.",
        ),
    ]

    for (
        protocolo,
        solicitante,
        resp,
        sistema_id,
        cena_id,
        modalidade,
        st,
        prioridade,
        cobertura_oculta,
        justificativa,
    ) in dados_pedidos:
        existente = (
            await db.execute(
                select(PedidoImageamento).where(PedidoImageamento.protocolo == protocolo)
            )
        ).scalar_one_or_none()
        if existente is None:
            pedido = PedidoImageamento(
                id=_uuid_sintetico(f"pedido:{protocolo}"),
                protocolo=protocolo,
                solicitante_id=solicitante.id,
                engenheiro_responsavel_id=resp.id if resp else None,
                sistema_espacial_id=sistema_id,
                cena_stac_id=cena_id,
                modalidade=modalidade.value,
                status=st.value,
                status_stapi=mapear_status_para_stapi(st),
                prioridade=prioridade.value,
                finalidade="MONITORAMENTO_OPERACIONAL_SINTETICO",
                orgao_demandante=solicitante.organizacao,
                geometria_aoi=from_shape(box(-48.1, -15.9, -47.7, -15.6), srid=4326)
                if modalidade == ModalidadePedido.NOVA_COLETA
                else None,
                bbox_aoi=[-48.1, -15.9, -47.7, -15.6]
                if modalidade == ModalidadePedido.NOVA_COLETA
                else None,
                janela_inicio=agora,
                janela_fim=agora + timedelta(days=5),
                justificativa=justificativa,
                motivo_rejeicao=justificativa if st == StatusPedido.REJEITADO else None,
                parametros_solicitados={"sintetico": True},
                possui_cobertura_acervo_oculta=cobertura_oculta,
                ordem_externa_zona3_id=f"Z3-SEED-{protocolo[-6:]}" if resp else None,
                historico=[
                    {
                        "status_anterior": None,
                        "status_novo": st.value,
                        "status_stapi": mapear_status_para_stapi(st),
                        "em_utc": agora.isoformat(),
                        "ator_id": str(solicitante.id),
                        "observacao": "Registro sintético inicial criado pelo seed.",
                        "visivel_solicitante": True,
                    }
                ],
            )
            db.add(pedido)

    await db.commit()


async def main() -> None:
    async with AsyncSessionLocal() as session:
        await executar_seed(session)
    print("[COPE-SEED] Seed sintético da Etapa B1 executado com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
