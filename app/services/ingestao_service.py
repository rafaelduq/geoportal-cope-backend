"""Serviço de ingestão catalogada de ativos leves COG preservando o dado bruto na Zona 3."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from geoalchemy2.shape import from_shape
from shapely.geometry import box, shape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import (
    ConflitoIngestaoCenaError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    TransicaoEstadoPedidoInvalidaError,
)
from app.models.auditoria import DecisaoAuditoria
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import StatusPedido, mapear_status_para_stapi
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import PerfilUsuario, Usuario
from app.schemas.cena_stac import CenaCompletaOut
from app.schemas.fila_cope import ConcluirIngestaoIn, ConcluirIngestaoOut
from app.schemas.pedido_imageamento import PedidoImageamentoEngenheiroOut
from app.services.audit_service import registrar_evento_auditoria
from app.services.connectors.base import SpaceSystemConnector
from app.services.fila_cope_service import (
    anexar_historico_append_only,
    carregar_pedido_ou_404,
)
from app.services.permissions import (
    calcular_envelope_grade_05,
    extrair_geojson_geometria,
    projetar_cena_para_usuario,
    validar_conta_ativa,
)
from app.services.storage_service import (
    BucketRole,
    MockS3StorageBackend,
    StorageBackend,
    resolver_nome_bucket,
    validar_segregacao_bucket,
)


async def concluir_ingestao_pedido(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: ConcluirIngestaoIn,
    conector: SpaceSystemConnector,
    storage: StorageBackend,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> ConcluirIngestaoOut:
    """Conclui coleta (EM_COLETA -> ENTREGUE), publica COG leve segregado e cataloga CenaStac."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_CONCLUIR_INGESTAO",
    )

    if pedido.status != StatusPedido.EM_COLETA.value:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=engenheiro.id,
            perfil_snapshot=engenheiro.perfil,
            status_conta_snapshot=engenheiro.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_CONCLUIR_INGESTAO",
            recurso_tipo="PEDIDO_IMAGEAMENTO",
            recurso_id=str(pedido.id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="TRANSICAO_ESTADO_INVALIDA",
            detalhes={"status_atual": pedido.status},
        )
        await db.commit()
        raise TransicaoEstadoPedidoInvalidaError(
            "A conclusão de ingestão exige que o pedido esteja no status EM_COLETA."
        )

    if not pedido.ordem_externa_zona3_id or pedido.sistema_espacial_id is None:
        raise ConflitoIngestaoCenaError(
            "Pedido em coleta sem ordem externa da Zona 3 ou sistema espacial vinculado."
        )

    sistema = (
        await db.execute(
            select(SistemaEspacial).where(SistemaEspacial.id == pedido.sistema_espacial_id)
        )
    ).scalar_one_or_none()
    if sistema is None:
        raise RecursoNaoEncontradoError("Sistema espacial vinculado ao pedido não encontrado.")

    if payload.classificacao == ClassificacaoCena.RESTRITA:
        origem_restricao = (payload.origem_restricao or "").strip()
        if not origem_restricao:
            raise RequisicaoInvalidaError(
                "Cenas catalogadas como RESTRITA exigem o preenchimento de 'origem_restricao'."
            )
    else:
        origem_restricao = None

    referencia_bruta = payload.referencia_bruta_zona3
    if not referencia_bruta:
        status_z3 = await conector.consultar_ordem_zona3(pedido.ordem_externa_zona3_id)
        referencia_bruta = status_z3.referencia_bruta_zona3
    if not referencia_bruta:
        raise ConflitoIngestaoCenaError(
            "Conector da Zona 3 não retornou 'referencia_bruta_zona3' para catalogação."
        )

    role_esperada = (
        BucketRole.COG_ABERTA
        if payload.classificacao == ClassificacaoCena.ABERTA
        else BucketRole.COG_RESTRITA
    )
    bucket_destino = resolver_nome_bucket(role_esperada, settings)

    resultado_cog = await conector.solicitar_publicacao_cog_leve(
        referencia_bruta_zona3=referencia_bruta,
        bucket_destino=bucket_destino,
    )
    role_validada = validar_segregacao_bucket(
        payload.classificacao,
        resultado_cog.bucket_destino,
        settings,
    )
    if len(resultado_cog.file_checksum_sha256 or "") != 64:
        raise ConflitoIngestaoCenaError(
            "Checksum SHA-256 inválido retornado na publicação do ativo leve COG."
        )

    if payload.geometria_footprint is not None:
        geojson_footprint = payload.geometria_footprint
    elif pedido.geometria_aoi is not None or pedido.bbox_aoi is not None:
        geojson_footprint = extrair_geojson_geometria(
            pedido.geometria_aoi,
            pedido.bbox_aoi or [-180.0, -90.0, 180.0, 90.0],
        )
    else:
        raise RequisicaoInvalidaError(
            "Informe 'geometria_footprint' quando o pedido não possuir AOI registrada."
        )

    poly = shape(geojson_footprint)
    bbox_real = [float(v) for v in poly.bounds]
    bbox_05, _ = calcular_envelope_grade_05(bbox_real)

    stac_id = (payload.stac_id or f"SINTETICO-{sistema.codigo}-{pedido.protocolo}").strip()
    existente = (
        await db.execute(select(CenaStac.id).where(CenaStac.stac_id == stac_id))
    ).scalar_one_or_none()
    if existente is not None:
        raise ConflitoIngestaoCenaError(
            f"Já existe uma cena STAC catalogada com o identificador '{stac_id}'."
        )

    if isinstance(storage, MockS3StorageBackend):
        storage.registrar_cog_mock(role_validada, resultado_cog.cog_key)

    agora = datetime.now(timezone.utc)
    data_aquisicao = payload.data_aquisicao or agora
    if data_aquisicao.tzinfo is None:
        data_aquisicao = data_aquisicao.replace(tzinfo=timezone.utc)

    polarizacoes = [
        p.strip().upper() for p in (payload.polarizacoes_disponiveis or []) if p.strip()
    ] or list(sistema.polarizacoes_bandas_suportadas[:2])

    nova_cena = CenaStac(
        id=uuid4(),
        stac_id=stac_id,
        sistema_espacial_id=sistema.id,
        data_aquisicao=data_aquisicao,
        geometria=from_shape(poly, srid=4326),
        bbox=bbox_real,
        envelope_grade_05=from_shape(box(*bbox_05), srid=4326),
        bbox_grade_05=bbox_05,
        classificacao=payload.classificacao.value,
        origem_restricao=origem_restricao,
        cog_bucket=resultado_cog.bucket_destino,
        cog_key=resultado_cog.cog_key,
        thumbnail_key=None,
        file_checksum_sha256=resultado_cog.file_checksum_sha256,
        polarizacoes_disponiveis=polarizacoes,
        tamanho_estimado_mb=resultado_cog.tamanho_estimado_mb,
        metadados_stac={
            **dict(payload.metadados_stac or {}),
            "pedido_protocolo": pedido.protocolo,
            "origem_ingestao": "SpaceSystemConnector",
        },
        referencia_bruta_zona3=referencia_bruta,
        criado_em=agora,
        atualizado_em=agora,
    )
    nova_cena.sistema_espacial = sistema
    db.add(nova_cena)
    await db.flush()

    if (
        nova_cena.classificacao == ClassificacaoCena.RESTRITA.value
        and payload.autorizar_solicitante_automaticamente
    ):
        solicitante = (
            await db.execute(
                select(Usuario).where(Usuario.id == pedido.solicitante_id).with_for_update()
            )
        ).scalar_one_or_none()
        if solicitante is not None and solicitante.perfil == PerfilUsuario.SOLICITANTE.value:
            validar_conta_ativa(solicitante)
            atuais = [UUID(str(item)) for item in (solicitante.cenas_restritas_autorizadas_ids or ())]
            if nova_cena.id not in atuais:
                solicitante.cenas_restritas_autorizadas_ids = [*atuais, nova_cena.id]
                solicitante.atualizado_em = agora

    pedido.cena_stac_id = nova_cena.id
    pedido.engenheiro_responsavel_id = engenheiro.id
    pedido.status = StatusPedido.ENTREGUE.value
    pedido.status_stapi = mapear_status_para_stapi(StatusPedido.ENTREGUE)

    anexar_historico_append_only(
        pedido,
        status_anterior=StatusPedido.EM_COLETA,
        status_novo=StatusPedido.ENTREGUE,
        ator_id=engenheiro.id,
        observacao=payload.observacao,
        visivel_solicitante=True,
    )
    anexar_historico_append_only(
        pedido,
        status_anterior=StatusPedido.ENTREGUE,
        status_novo=StatusPedido.ENTREGUE,
        ator_id=engenheiro.id,
        observacao=(
            f"Ingestão COG catalogada ({nova_cena.stac_id}) em {nova_cena.cog_bucket}/{nova_cena.cog_key}; "
            f"dado bruto preservado na Zona 3 ({referencia_bruta})."
        ),
        visivel_solicitante=False,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_CONCLUIR_INGESTAO",
        recurso_tipo="CENA_STAC",
        recurso_id=str(nova_cena.id),
        classificacao_recurso=nova_cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="INGESTAO_COG_CONCLUIDA",
        detalhes={
            "pedido_id": str(pedido.id),
            "protocolo": pedido.protocolo,
            "stac_id": nova_cena.stac_id,
            "cog_bucket": nova_cena.cog_bucket,
            "cog_key": nova_cena.cog_key,
            "checksum_sha256": nova_cena.file_checksum_sha256,
        },
    )
    await db.commit()

    projecao = projetar_cena_para_usuario(
        engenheiro,
        nova_cena,
        sistema_codigo=sistema.codigo,
        tipo_sensor=sistema.tipo_sensor,
    )
    assert isinstance(projecao, CenaCompletaOut)

    return ConcluirIngestaoOut(
        pedido=PedidoImageamentoEngenheiroOut.de_modelo(pedido),
        cena_catalogada=projecao,
        dado_bruto_preservado_zona3=True,
    )
