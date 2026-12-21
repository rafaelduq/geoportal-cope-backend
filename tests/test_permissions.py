"""Testes unitários puros fail-closed (100% sem banco de dados externo)."""

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.exceptions import (
    AcessoNegadoError,
    CenaRestritaRequerLiberacaoError,
    ContaInativaOuBloqueadaError,
    RecursoNaoEncontradoError,
    SegregacaoAdminError,
)
from app.models.pedido_imageamento import (
    ModalidadePedido,
    StatusPedido,
    mapear_stapi_para_status_interno,
    mapear_status_para_stapi,
)
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.schemas.cena_stac import (
    CenaCompletaOut,
    CenaRestritaDescobertaOut,
    OperacaoConteudoCena,
)
from app.schemas.pedido_imageamento import (
    PedidoImageamentoEngenheiroOut,
    PedidoImageamentoSolicitanteOut,
)
from app.services.permissions import (
    autorizar_acesso_conteudo_cena,
    calcular_envelope_grade_05,
    projetar_cena_para_usuario,
)
from tests.conftest import CenaFake, UsuarioFake


@pytest.mark.parametrize("perfil", [p.value for p in PerfilUsuario])
@pytest.mark.parametrize("status_conta", [StatusConta.INATIVA.value, StatusConta.BLOQUEADA.value])
def test_contas_nao_ativas_bloqueadas_em_todas_operacoes(
    perfil: str,
    status_conta: str,
    cena_aberta: CenaFake,
    cena_restrita: CenaFake,
) -> None:
    usuario = UsuarioFake(
        perfil=perfil,
        status_conta=status_conta,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )

    with pytest.raises(ContaInativaOuBloqueadaError):
        projetar_cena_para_usuario(
            usuario, cena_aberta, sistema_codigo="COPE-OPT-BR1", tipo_sensor="OPTICO"
        )
    with pytest.raises(ContaInativaOuBloqueadaError):
        projetar_cena_para_usuario(
            usuario, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
        )
    for operacao in OperacaoConteudoCena:
        with pytest.raises(ContaInativaOuBloqueadaError):
            autorizar_acesso_conteudo_cena(usuario, cena_aberta, operacao)
        with pytest.raises(ContaInativaOuBloqueadaError):
            autorizar_acesso_conteudo_cena(usuario, cena_restrita, operacao)


def test_silencioso_omite_completamente_cena_restrita(cena_restrita: CenaFake) -> None:
    solicitante = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    resultado = projetar_cena_para_usuario(
        solicitante, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
    )
    assert resultado is None

    for operacao in OperacaoConteudoCena:
        with pytest.raises(RecursoNaoEncontradoError):
            autorizar_acesso_conteudo_cena(solicitante, cena_restrita, operacao)


def test_descoberta_liberacao_nao_vaza_bbox_hash_miniatura_ou_cog(
    cena_restrita: CenaFake,
) -> None:
    solicitante = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )
    projecao = projetar_cena_para_usuario(
        solicitante, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
    )

    assert isinstance(projecao, CenaRestritaDescobertaOut)
    payload = projecao.model_dump(mode="json")
    payload_texto = json.dumps(payload, ensure_ascii=False)

    # Chaves proibidas nunca devem existir na projeção de descoberta
    chaves_proibidas = {
        "stac_id",
        "bbox",
        "geometria",
        "file_checksum_sha256",
        "cog_bucket",
        "cog_key",
        "cog_url",
        "thumbnail_key",
        "thumbnail_url",
        "origem_restricao",
        "referencia_bruta_zona3",
        "tamanho_estimado_mb",
    }
    assert chaves_proibidas.isdisjoint(payload.keys())

    # Prova textual: nenhum segredo aparece serializado no JSON bruto
    assert cena_restrita.file_checksum_sha256 not in payload_texto
    assert cena_restrita.cog_key not in payload_texto
    assert cena_restrita.cog_bucket not in payload_texto
    assert str(cena_restrita.thumbnail_key) not in payload_texto
    assert str(cena_restrita.origem_restricao) not in payload_texto
    assert str(cena_restrita.referencia_bruta_zona3) not in payload_texto
    assert cena_restrita.stac_id not in payload_texto
    for coord in cena_restrita.bbox:
        assert str(coord) not in payload_texto

    # Grade de 0,5° contém a cena real e usa múltiplos exatos de 0,5°
    b05 = payload["bbox_regional_05"]
    assert b05 != cena_restrita.bbox
    assert b05[0] <= cena_restrita.bbox[0]
    assert b05[1] <= cena_restrita.bbox[1]
    assert b05[2] >= cena_restrita.bbox[2]
    assert b05[3] >= cena_restrita.bbox[3]
    for valor in b05:
        assert (valor * 2).is_integer()

    for operacao in OperacaoConteudoCena:
        with pytest.raises(CenaRestritaRequerLiberacaoError):
            autorizar_acesso_conteudo_cena(solicitante, cena_restrita, operacao)


def test_calcular_envelope_grade_05_garante_largura_minima_na_borda() -> None:
    bbox_05, geojson_05 = calcular_envelope_grade_05([-50.0, -10.0, -50.0, -10.0])
    assert bbox_05 == [-50.0, -10.0, -49.5, -9.5]
    assert geojson_05["type"] == "Polygon"


def test_solicitante_autorizado_nominal_e_engenheiro_recebem_cena_completa(
    cena_restrita: CenaFake,
) -> None:
    solicitante_autorizado = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )
    engenheiro = UsuarioFake(
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )

    for usuario in (solicitante_autorizado, engenheiro):
        projecao = projetar_cena_para_usuario(
            usuario, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
        )
        assert isinstance(projecao, CenaCompletaOut)
        assert projecao.file_checksum_sha256 == cena_restrita.file_checksum_sha256
        for operacao in OperacaoConteudoCena:
            autorizar_acesso_conteudo_cena(usuario, cena_restrita, operacao)


def test_admin_bloqueado_em_cena_restrita_mesmo_com_id_autorizado(
    cena_aberta: CenaFake,
    cena_restrita: CenaFake,
) -> None:
    # Caso extremo: mesmo que um ID restrito apareça indevidamente na lista do ADMIN,
    # a segregação de funções deve prevalecer fail-closed no servidor.
    admin_desc = UsuarioFake(
        perfil=PerfilUsuario.ADMIN.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )
    admin_sil = UsuarioFake(
        perfil=PerfilUsuario.ADMIN.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )

    assert isinstance(
        projetar_cena_para_usuario(
            admin_desc, cena_aberta, sistema_codigo="COPE-OPT-BR1", tipo_sensor="OPTICO"
        ),
        CenaCompletaOut,
    )
    assert isinstance(
        projetar_cena_para_usuario(
            admin_desc, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
        ),
        CenaRestritaDescobertaOut,
    )
    assert (
        projetar_cena_para_usuario(
            admin_sil, cena_restrita, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
        )
        is None
    )

    for operacao in OperacaoConteudoCena:
        with pytest.raises(SegregacaoAdminError):
            autorizar_acesso_conteudo_cena(admin_desc, cena_restrita, operacao)
        with pytest.raises(SegregacaoAdminError):
            autorizar_acesso_conteudo_cena(admin_sil, cena_restrita, operacao)


def test_default_deny_perfil_classificacao_e_escopo_desconhecidos(cena_aberta: CenaFake) -> None:
    perfil_inexistente = UsuarioFake(perfil="CCOI")  # Perfil proibido pelo domínio
    with pytest.raises(AcessoNegadoError):
        projetar_cena_para_usuario(
            perfil_inexistente, cena_aberta, sistema_codigo="COPE-OPT-BR1", tipo_sensor="OPTICO"
        )

    cena_invalida = CenaFake(classificacao="ULTRA_SECRETA")
    usuario_valido = UsuarioFake(perfil=PerfilUsuario.ENGENHEIRO_COPE.value)
    with pytest.raises(AcessoNegadoError):
        projetar_cena_para_usuario(
            usuario_valido, cena_invalida, sistema_codigo="COPE-SAR-X1", tipo_sensor="SAR"
        )


def test_apenas_tres_perfis_no_dominio_sem_ccoi() -> None:
    assert {p.value for p in PerfilUsuario} == {"SOLICITANTE", "ENGENHEIRO_COPE", "ADMIN"}


def test_status_pedido_alinhado_ao_frontend_e_mapeamento_stapi() -> None:
    esperados = {
        "SOLICITADO",
        "TRIAGEM",
        "AGUARDANDO_LIBERACAO",
        "APROVADO",
        "EM_COLETA",
        "ENTREGUE",
        "REJEITADO",
    }
    assert {s.value for s in StatusPedido} == esperados
    for status in StatusPedido:
        stapi = mapear_status_para_stapi(status)
        assert mapear_stapi_para_status_interno(stapi) == status


def test_pedido_schema_omite_cobertura_oculta_para_solicitante() -> None:
    agora = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)

    class PedidoFake:
        id = uuid4()
        protocolo = "COPE-2026-999999"
        solicitante_id = uuid4()
        engenheiro_responsavel_id = uuid4()
        sistema_espacial_id = uuid4()
        cena_stac_id = None
        modalidade = ModalidadePedido.NOVA_COLETA.value
        status = StatusPedido.TRIAGEM.value
        status_stapi = "pending"
        janela_inicio = agora
        janela_fim = agora
        justificativa = "Justificativa sintética"
        parametros_solicitados = {}
        possui_cobertura_acervo_oculta = True
        ordem_externa_zona3_id = "Z3-INTERNO-123"
        historico = [
            {
                "status_anterior": None,
                "status_novo": "SOLICITADO",
                "status_stapi": "received",
                "em_utc": agora.isoformat(),
                "ator_id": str(uuid4()),
                "observacao": "Pedido aberto.",
                "visivel_solicitante": True,
            },
            {
                "status_anterior": "SOLICITADO",
                "status_novo": "TRIAGEM",
                "status_stapi": "pending",
                "em_utc": agora.isoformat(),
                "ator_id": str(uuid4()),
                "observacao": "Cobertura restrita localizada em acervo oculto.",
                "visivel_solicitante": False,
            },
        ]
        criado_em = agora
        atualizado_em = agora

    pedido = PedidoFake()
    visao_solicitante = PedidoImageamentoSolicitanteOut.de_modelo(pedido).model_dump(mode="json")
    visao_engenheiro = PedidoImageamentoEngenheiroOut.de_modelo(pedido).model_dump(mode="json")

    assert "possui_cobertura_acervo_oculta" not in visao_solicitante
    assert "ordem_externa_zona3_id" not in visao_solicitante
    assert len(visao_solicitante["historico"]) == 1
    assert "acervo oculto" not in json.dumps(visao_solicitante)

    assert visao_engenheiro["possui_cobertura_acervo_oculta"] is True
    assert len(visao_engenheiro["historico"]) == 2


@pytest.mark.parametrize(
    ("url_entrada", "esperado"),
    [
        ("postgres://u:p@host:5432/db", "postgresql+asyncpg://u:p@host:5432/db"),
        ("postgresql://u:p@host:5432/db", "postgresql+asyncpg://u:p@host:5432/db"),
        ("postgresql+asyncpg://u:p@host:5432/db", "postgresql+asyncpg://u:p@host:5432/db"),
    ],
)
def test_normalizacao_database_url_railway(url_entrada: str, esperado: str) -> None:
    cfg = Settings(DATABASE_URL=url_entrada)
    assert cfg.DATABASE_URL == esperado
