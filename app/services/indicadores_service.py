"""Serviço de agregação server-side do Painel de Indicadores (zero-leak por perfil)."""

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from shapely.geometry import shape
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import JobEntrega, ModoEntrega, StatusJobEntrega
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import PerfilUsuario, StatusConta, Usuario
from app.schemas.indicadores import (
    AlertasPorSeveridadeOut,
    AuditoriaPeriodoOut,
    CargaSistemaOut,
    CenaVinculadaResumoOut,
    DistribuicaoPorSensorOut,
    DistribuicaoPrioridadeOut,
    EntregasIndicadoresOut,
    EntregasPorModalidadeOut,
    EtapaFunilIndicadores,
    EtapaFunilOut,
    FiltroSensorIndicadores,
    GovernancaSegurancaOut,
    HigieneContasIndicadoresOut,
    IndicadoresKpisOut,
    IndicadoresResponseOut,
    OrgaoDemandanteOut,
    PeriodoIndicadores,
    RastreabilidadePedidoOut,
    RegiaoDemandadaOut,
    StatusIntegridadeEntrega,
    TemposPorEtapaOut,
    VolumeSensorOut,
)
from app.services.admin_service import obter_indicadores_higiene_contas
from app.services.fila_cope_service import STATUS_PEDIDO_ABERTOS
from app.services.permissions import (
    extrair_geojson_geometria,
    projetar_cena_para_usuario,
    validar_conta_ativa,
)

ORDEM_FUNIL: tuple[EtapaFunilIndicadores, ...] = (
    EtapaFunilIndicadores.ENTRADA,
    EtapaFunilIndicadores.TRIAGEM,
    EtapaFunilIndicadores.APROVADO,
    EtapaFunilIndicadores.EM_COLETA,
    EtapaFunilIndicadores.ENTREGUE,
    EtapaFunilIndicadores.REJEITADO,
)

MAPA_STATUS_PARA_FUNIL: dict[str, EtapaFunilIndicadores] = {
    StatusPedido.SOLICITADO.value: EtapaFunilIndicadores.ENTRADA,
    StatusPedido.TRIAGEM.value: EtapaFunilIndicadores.TRIAGEM,
    StatusPedido.AGUARDANDO_LIBERACAO.value: EtapaFunilIndicadores.TRIAGEM,
    StatusPedido.APROVADO.value: EtapaFunilIndicadores.APROVADO,
    StatusPedido.EM_COLETA.value: EtapaFunilIndicadores.EM_COLETA,
    StatusPedido.ENTREGUE.value: EtapaFunilIndicadores.ENTREGUE,
    StatusPedido.REJEITADO.value: EtapaFunilIndicadores.REJEITADO,
}

STATUS_ALERTA_ABERTOS = frozenset({StatusAlerta.ABERTO.value, StatusAlerta.EM_ANALISE.value})
STATUS_ALERTA_RESOLVIDOS = frozenset(
    {StatusAlerta.EXPORTADO_ETIR.value, StatusAlerta.ENCERRADO.value}
)

PADRAO_COORDENADAS = re.compile(r"-?\d+\.\d{2,}")
DIAS_POR_PERIODO: dict[PeriodoIndicadores, int | None] = {
    PeriodoIndicadores.SETE_DIAS: 7,
    PeriodoIndicadores.TRINTA_DIAS: 30,
    PeriodoIndicadores.NOVENTA_DIAS: 90,
    PeriodoIndicadores.TUDO: None,
}


def _normalizar_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _percentual(parte: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((parte / total) * 100.0, 2)


def _parsear_iso_utc(valor: Any) -> datetime | None:
    if isinstance(valor, datetime):
        return _normalizar_utc(valor)
    if not isinstance(valor, str) or not valor.strip():
        return None
    texto = valor.strip()
    if texto.endswith("Z"):
        texto = texto[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(texto)
    except ValueError:
        return None
    return _normalizar_utc(dt)


def calcular_inicio_periodo(periodo: PeriodoIndicadores, agora: datetime) -> datetime | None:
    """Retorna o timestamp inicial UTC do período ou None para histórico completo."""
    dias = DIAS_POR_PERIODO[periodo]
    if dias is None:
        return None
    return agora - timedelta(days=dias)


def classificar_familia_sensor(sistema: SistemaEspacial | None) -> str:
    """Mapeia dinamicamente um sistema espacial para SAR, OPTICO ou COMERCIAL."""
    if sistema is None:
        return "OPTICO"

    tipo = str(getattr(sistema, "tipo_sensor", "") or "").upper()
    operador = str(getattr(sistema, "operador", "") or "").upper()
    codigo = str(getattr(sistema, "codigo", "") or "").upper()
    params = getattr(sistema, "parametros_conector", None) or {}

    if (
        "COMERCIAL" in tipo
        or "COMERCIAL" in operador
        or "COMERCIAL" in codigo
        or (isinstance(params, dict) and params.get("comercial") is True)
        or (
            isinstance(params, dict)
            and str(params.get("categoria", "")).upper() == "COMERCIAL"
        )
        or (
            isinstance(params, dict)
            and str(params.get("origem", "")).upper() == "COMERCIAL"
        )
    ):
        return "COMERCIAL"

    if "SAR" in tipo or "RADAR" in tipo:
        return "SAR"

    return "OPTICO"


def _sanitizar_rotulo_regiao(valor: Any) -> str | None:
    if not isinstance(valor, str):
        return None
    limpo = valor.strip()
    if not limpo or len(limpo) > 80:
        return None
    if PADRAO_COORDENADAS.search(limpo):
        return None
    return limpo


def _classificar_macrorregiao_brasil(bbox: list[float] | None) -> str:
    if not bbox or len(bbox) != 4:
        return "Não especificada"
    lon = (float(bbox[0]) + float(bbox[2])) / 2.0
    lat = (float(bbox[1]) + float(bbox[3])) / 2.0

    if lon > -40.5 and lat < -14.0:
        return "Atlântico Sul"
    if lat >= -5.0 and lon < -45.0:
        return "Região Norte"
    if lat >= -16.0 and lon >= -45.0:
        return "Região Nordeste"
    if lat < -24.5:
        return "Região Sul"
    if lat < -18.0 and lon >= -51.0:
        return "Região Sudeste"
    return "Região Centro-Oeste"


def _extrair_regiao_segura_pedido(
    pedido: PedidoImageamento,
    cenas_visiveis_por_id: dict[UUID, CenaStac],
) -> str:
    """Resolve rótulo macro de região sem jamais vazar dados de cenas RESTRITA ocultas."""
    if pedido.cena_stac_id is not None:
        cena_visivel = cenas_visiveis_por_id.get(pedido.cena_stac_id)
        if cena_visivel is None:
            return "Área de Acesso Restrito"
        meta = getattr(cena_visivel, "metadados_stac", None) or {}
        rotulo_meta = _sanitizar_rotulo_regiao(meta.get("regiao"))
        if rotulo_meta:
            return rotulo_meta
        return _classificar_macrorregiao_brasil(getattr(cena_visivel, "bbox", None))

    params = getattr(pedido, "parametros_solicitados", None) or {}
    rotulo_param = _sanitizar_rotulo_regiao(params.get("regiao"))
    if rotulo_param:
        return rotulo_param
    return _classificar_macrorregiao_brasil(getattr(pedido, "bbox_aoi", None))


def _titulo_resumido_pedido(pedido: PedidoImageamento) -> str:
    params = getattr(pedido, "parametros_solicitados", None) or {}
    titulo_param = params.get("titulo")
    if isinstance(titulo_param, str) and titulo_param.strip():
        return titulo_param.strip()[:120]
    if pedido.finalidade and pedido.finalidade.strip():
        return pedido.finalidade.strip()[:120]
    just = (pedido.justificativa or "").strip()
    if len(just) > 80:
        return just[:77].rstrip() + "..."
    return just or pedido.protocolo


def _eventos_historico_visiveis(
    pedido: PedidoImageamento,
    *,
    is_solicitante: bool,
) -> list[dict[str, Any]]:
    eventos = list(getattr(pedido, "historico", None) or [])
    if is_solicitante:
        eventos = [ev for ev in eventos if isinstance(ev, dict) and ev.get("visivel_solicitante", True)]
    else:
        eventos = [ev for ev in eventos if isinstance(ev, dict)]
    return sorted(
        eventos,
        key=lambda ev: _parsear_iso_utc(ev.get("em_utc")) or _normalizar_utc(pedido.criado_em) or datetime.min.replace(tzinfo=timezone.utc),
    )


def _pedido_atendido_pelo_acervo(pedido: PedidoImageamento) -> bool:
    return pedido.modalidade == ModalidadePedido.ATENDIMENTO_ACERVO.value or (
        pedido.modalidade == ModalidadePedido.NOVA_COLETA.value
        and pedido.status == StatusPedido.ENTREGUE.value
        and pedido.cena_stac_id is not None
        and not pedido.ordem_externa_zona3_id
    )


def _calcular_tempo_entrega_pedido_horas(
    pedido: PedidoImageamento,
    *,
    is_solicitante: bool,
) -> float:
    inicio = _normalizar_utc(pedido.criado_em)
    fim = _normalizar_utc(pedido.atualizado_em)
    for ev in _eventos_historico_visiveis(pedido, is_solicitante=is_solicitante):
        if str(ev.get("status_novo", "")) == StatusPedido.ENTREGUE.value:
            ts = _parsear_iso_utc(ev.get("em_utc"))
            if ts is not None:
                fim = ts
    if inicio is None or fim is None:
        return 0.0
    return max(0.0, (fim - inicio).total_seconds() / 3600.0)


def _acumular_tempos_por_etapa(
    pedidos: list[PedidoImageamento],
    *,
    is_solicitante: bool,
) -> TemposPorEtapaOut:
    amostras: dict[str, list[float]] = defaultdict(list)
    etapas_alvo = {
        EtapaFunilIndicadores.ENTRADA.value,
        EtapaFunilIndicadores.TRIAGEM.value,
        EtapaFunilIndicadores.APROVADO.value,
        EtapaFunilIndicadores.EM_COLETA.value,
    }

    for pedido in pedidos:
        eventos = _eventos_historico_visiveis(pedido, is_solicitante=is_solicitante)
        if not eventos:
            continue

        sequencia: list[tuple[datetime, str]] = []
        criado_em = _normalizar_utc(pedido.criado_em)

        primeiro = eventos[0]
        st_ant = primeiro.get("status_anterior")
        st_nov = primeiro.get("status_novo")
        if st_ant and st_ant != st_nov and criado_em is not None:
            etapa_ant = MAPA_STATUS_PARA_FUNIL.get(str(st_ant))
            if etapa_ant is not None:
                sequencia.append((criado_em, etapa_ant.value))

        for ev in eventos:
            ts = _parsear_iso_utc(ev.get("em_utc"))
            etapa = MAPA_STATUS_PARA_FUNIL.get(str(ev.get("status_novo", "")))
            if ts is None or etapa is None:
                continue
            if not sequencia or sequencia[-1][1] != etapa.value:
                sequencia.append((ts, etapa.value))

        for idx in range(len(sequencia) - 1):
            t_in, etapa_a = sequencia[idx]
            t_out, _ = sequencia[idx + 1]
            if etapa_a in etapas_alvo:
                duracao_h = max(0.0, (t_out - t_in).total_seconds() / 3600.0)
                amostras[etapa_a].append(duracao_h)

    def _media_ou_none(chave: str) -> float | None:
        valores = amostras.get(chave)
        if not valores:
            return None
        return round(sum(valores) / len(valores), 2)

    return TemposPorEtapaOut(
        ENTRADA=_media_ou_none(EtapaFunilIndicadores.ENTRADA.value),
        TRIAGEM=_media_ou_none(EtapaFunilIndicadores.TRIAGEM.value),
        APROVADO=_media_ou_none(EtapaFunilIndicadores.APROVADO.value),
        EM_COLETA=_media_ou_none(EtapaFunilIndicadores.EM_COLETA.value),
    )


def _contar_concorrentes_ativos(pedidos_abertos: list[PedidoImageamento]) -> int:
    """Conta pedidos abertos que concorrem espacial e temporalmente dentro do mesmo escopo."""
    if len(pedidos_abertos) < 2:
        return 0

    geometrias: dict[UUID, Any] = {}
    for p in pedidos_abertos:
        if p.sistema_espacial_id is None:
            continue
        if p.geometria_aoi is None and not p.bbox_aoi:
            continue
        try:
            geojson = extrair_geojson_geometria(
                p.geometria_aoi,
                p.bbox_aoi or [-180.0, -90.0, 180.0, 90.0],
            )
            geometrias[p.id] = shape(geojson)
        except Exception:
            continue

    ids_concorrentes: set[UUID] = set()
    lista = list(pedidos_abertos)
    for i in range(len(lista)):
        p1 = lista[i]
        geom1 = geometrias.get(p1.id)
        if geom1 is None:
            continue
        j1_ini = _normalizar_utc(p1.janela_inicio)
        j1_fim = _normalizar_utc(p1.janela_fim)

        for j in range(i + 1, len(lista)):
            p2 = lista[j]
            if p1.sistema_espacial_id != p2.sistema_espacial_id:
                continue
            geom2 = geometrias.get(p2.id)
            if geom2 is None:
                continue
            j2_ini = _normalizar_utc(p2.janela_inicio)
            j2_fim = _normalizar_utc(p2.janela_fim)

            if j1_ini is not None and j2_fim is not None and j1_ini > j2_fim:
                continue
            if j2_ini is not None and j1_fim is not None and j2_ini > j1_fim:
                continue
            if geom1.intersects(geom2):
                ids_concorrentes.add(p1.id)
                ids_concorrentes.add(p2.id)

    return len(ids_concorrentes)


def _marcos_concluidos_pedido(
    pedido: PedidoImageamento,
    *,
    is_solicitante: bool,
    cena_visivel: bool,
) -> list[str]:
    statuses_vistos: set[str] = {pedido.status}
    for ev in _eventos_historico_visiveis(pedido, is_solicitante=is_solicitante):
        if ev.get("status_anterior"):
            statuses_vistos.add(str(ev["status_anterior"]))
        if ev.get("status_novo"):
            statuses_vistos.add(str(ev["status_novo"]))

    marcos = ["Abertura"]
    if statuses_vistos & {
        StatusPedido.TRIAGEM.value,
        StatusPedido.AGUARDANDO_LIBERACAO.value,
        StatusPedido.APROVADO.value,
        StatusPedido.EM_COLETA.value,
        StatusPedido.ENTREGUE.value,
    }:
        marcos.append("Triagem")
    if statuses_vistos & {
        StatusPedido.APROVADO.value,
        StatusPedido.EM_COLETA.value,
        StatusPedido.ENTREGUE.value,
    }:
        marcos.append("Aprovação")
    if StatusPedido.EM_COLETA.value in statuses_vistos:
        marcos.append("Em Coleta")
    if pedido.status == StatusPedido.ENTREGUE.value or (
        cena_visivel and pedido.modalidade == ModalidadePedido.ATENDIMENTO_ACERVO.value
    ):
        marcos.append("Catalogada")
    if pedido.status == StatusPedido.ENTREGUE.value:
        marcos.append("Entregue")
    return marcos


def _status_integridade_pedido(
    pedido: PedidoImageamento,
    ultimo_job: JobEntrega | None,
) -> StatusIntegridadeEntrega:
    if ultimo_job is not None:
        if ultimo_job.status == StatusJobEntrega.PRONTO.value and ultimo_job.sha256_pacote:
            return StatusIntegridadeEntrega.INTEGRIDADE_VERIFICADA
        if ultimo_job.status == StatusJobEntrega.EXPIRADO.value and ultimo_job.concluido_em is not None:
            return StatusIntegridadeEntrega.INTEGRIDADE_VERIFICADA
        if ultimo_job.status in {
            StatusJobEntrega.ENFILEIRADO.value,
            StatusJobEntrega.PROCESSANDO.value,
        }:
            return StatusIntegridadeEntrega.EM_PREPARO
        if ultimo_job.status == StatusJobEntrega.FALHOU.value:
            return StatusIntegridadeEntrega.FALHA_ENTREGA

    if pedido.status == StatusPedido.ENTREGUE.value:
        return StatusIntegridadeEntrega.DISPONIVEL_ACERVO
    if pedido.status == StatusPedido.REJEITADO.value:
        return StatusIntegridadeEntrega.NAO_APLICAVEL
    return StatusIntegridadeEntrega.PENDENTE


def construir_query_cenas_visiveis_indicadores(usuario: Usuario):
    """Constrói consulta SQL de cenas respeitando visibilidade fail-closed por perfil."""
    validar_conta_ativa(usuario)
    stmt = select(CenaStac)
    perfil = PerfilUsuario(usuario.perfil)
    autorizadas = [UUID(str(item)) for item in (usuario.cenas_restritas_autorizadas_ids or ())]

    if perfil == PerfilUsuario.ENGENHEIRO_COPE:
        return stmt
    if perfil == PerfilUsuario.SOLICITANTE:
        if autorizadas:
            return stmt.where(
                or_(
                    CenaStac.classificacao == ClassificacaoCena.ABERTA.value,
                    CenaStac.id.in_(autorizadas),
                )
            )
        return stmt.where(CenaStac.classificacao == ClassificacaoCena.ABERTA.value)
    # ADMIN: apenas cenas ABERTA (segregação de funções zero-leak).
    return stmt.where(CenaStac.classificacao == ClassificacaoCena.ABERTA.value)


async def obter_indicadores_painel(
    db: AsyncSession,
    *,
    usuario: Usuario,
    settings: Settings,
    periodo: PeriodoIndicadores = PeriodoIndicadores.TRINTA_DIAS,
    sensor: FiltroSensorIndicadores = FiltroSensorIndicadores.TODOS,
    limite_rastreabilidade: int = 50,
    agora_ref: datetime | None = None,
) -> IndicadoresResponseOut:
    """Agrega KPIs, funil, tempos, sensores, entregas e governança no escopo do usuário."""
    validar_conta_ativa(usuario)
    perfil = PerfilUsuario(usuario.perfil)
    is_solicitante = perfil == PerfilUsuario.SOLICITANTE
    is_admin = perfil == PerfilUsuario.ADMIN

    agora = _normalizar_utc(agora_ref) or datetime.now(timezone.utc)
    desde = calcular_inicio_periodo(periodo, agora)

    # 1. Sistemas espaciais dinâmicos
    sistemas = list(
        (await db.execute(select(SistemaEspacial).order_by(SistemaEspacial.codigo.asc())))
        .scalars()
        .all()
    )
    sistemas_por_id: dict[UUID, SistemaEspacial] = {s.id: s for s in sistemas}
    familia_por_sistema_id: dict[UUID, str] = {
        s.id: classificar_familia_sensor(s) for s in sistemas
    }

    # 2. Cenas visíveis (SQL + defesa em profundidade via permissions.py)
    stmt_cenas = construir_query_cenas_visiveis_indicadores(usuario)
    cenas_raw = (await db.execute(stmt_cenas)).unique().scalars().all()
    cenas_visiveis: list[CenaStac] = []
    for cena in cenas_raw:
        sistema = sistemas_por_id.get(cena.sistema_espacial_id) or getattr(cena, "sistema_espacial", None)
        if sistema is not None and cena.sistema_espacial_id not in sistemas_por_id:
            sistemas_por_id[sistema.id] = sistema
            familia_por_sistema_id[sistema.id] = classificar_familia_sensor(sistema)
        cod_sis = getattr(sistema, "codigo", "DESCONHECIDO")
        tipo_sis = getattr(sistema, "tipo_sensor", "OPTICO")
        if (
            projetar_cena_para_usuario(
                usuario,
                cena,
                sistema_codigo=cod_sis,
                tipo_sensor=tipo_sis,
            )
            is not None
        ):
            cenas_visiveis.append(cena)

    cenas_visiveis_por_id: dict[UUID, CenaStac] = {c.id: c for c in cenas_visiveis}

    if sensor != FiltroSensorIndicadores.TODOS:
        cenas_filtradas = [
            c
            for c in cenas_visiveis
            if familia_por_sistema_id.get(c.sistema_espacial_id, "OPTICO") == sensor.value
        ]
    else:
        cenas_filtradas = list(cenas_visiveis)

    # 3. Pedidos no escopo autorizado e janela temporal
    stmt_pedidos = select(PedidoImageamento)
    if is_solicitante:
        stmt_pedidos = stmt_pedidos.where(PedidoImageamento.solicitante_id == usuario.id)
    if desde is not None:
        stmt_pedidos = stmt_pedidos.where(PedidoImageamento.criado_em >= desde)
    pedidos_raw = list((await db.execute(stmt_pedidos)).scalars().all())

    def _familia_sensor_pedido(pedido: PedidoImageamento) -> str:
        if pedido.sistema_espacial_id is not None:
            return familia_por_sistema_id.get(pedido.sistema_espacial_id, "OPTICO")
        if pedido.cena_stac_id is not None and pedido.cena_stac_id in cenas_visiveis_por_id:
            cena_v = cenas_visiveis_por_id[pedido.cena_stac_id]
            return familia_por_sistema_id.get(cena_v.sistema_espacial_id, "OPTICO")
        return "OPTICO"

    pedidos_filtrados: list[PedidoImageamento] = []
    for p in pedidos_raw:
        if is_solicitante and p.solicitante_id != usuario.id:
            continue
        criado_utc = _normalizar_utc(p.criado_em)
        if desde is not None and criado_utc is not None and criado_utc < desde:
            continue
        if sensor != FiltroSensorIndicadores.TODOS and _familia_sensor_pedido(p) != sensor.value:
            continue
        pedidos_filtrados.append(p)

    # 4. Jobs de entrega no escopo autorizado e janela temporal
    stmt_jobs = select(JobEntrega)
    if is_solicitante:
        stmt_jobs = stmt_jobs.where(JobEntrega.solicitante_id == usuario.id)
    if desde is not None:
        stmt_jobs = stmt_jobs.where(JobEntrega.criado_em >= desde)
    jobs_raw = list((await db.execute(stmt_jobs)).scalars().all())

    pedidos_por_id: dict[UUID, PedidoImageamento] = {p.id: p for p in pedidos_filtrados}
    jobs_filtrados: list[JobEntrega] = []
    for job in jobs_raw:
        if is_solicitante:
            if job.solicitante_id != usuario.id:
                continue
            if job.cena_stac_id not in cenas_visiveis_por_id:
                continue
        criado_utc = _normalizar_utc(job.criado_em)
        if desde is not None and criado_utc is not None and criado_utc < desde:
            continue
        if sensor != FiltroSensorIndicadores.TODOS:
            if job.cena_stac_id in cenas_visiveis_por_id:
                fam_job = familia_por_sistema_id.get(
                    cenas_visiveis_por_id[job.cena_stac_id].sistema_espacial_id,
                    "OPTICO",
                )
                if fam_job != sensor.value:
                    continue
            elif job.pedido_id is not None and job.pedido_id in pedidos_por_id:
                if _familia_sensor_pedido(pedidos_por_id[job.pedido_id]) != sensor.value:
                    continue
            else:
                continue
        jobs_filtrados.append(job)

    # 5. KPIs consolidados
    total_demandas = len(pedidos_filtrados)
    em_aberto = sum(1 for p in pedidos_filtrados if p.status in STATUS_PEDIDO_ABERTOS)
    atendidas = sum(1 for p in pedidos_filtrados if p.status == StatusPedido.ENTREGUE.value)
    rejeitadas = sum(1 for p in pedidos_filtrados if p.status == StatusPedido.REJEITADO.value)

    aproveitados = sum(
        1
        for p in pedidos_filtrados
        if _pedido_atendido_pelo_acervo(p)
        or p.modalidade == ModalidadePedido.LIBERACAO_ACESSO.value
    )
    if is_solicitante:
        # Zero-leak: SOLICITANTE jamais lê ou contabiliza possui_cobertura_acervo_oculta.
        duplicidades_evitadas = sum(1 for p in pedidos_filtrados if _pedido_atendido_pelo_acervo(p))
    else:
        duplicidades_evitadas = sum(
            1
            for p in pedidos_filtrados
            if _pedido_atendido_pelo_acervo(p) or bool(getattr(p, "possui_cobertura_acervo_oculta", False))
        )

    tempos_entrega = [
        _calcular_tempo_entrega_pedido_horas(p, is_solicitante=is_solicitante)
        for p in pedidos_filtrados
        if p.status == StatusPedido.ENTREGUE.value
    ]
    tempo_medio_entrega_horas = (
        round(sum(tempos_entrega) / len(tempos_entrega), 2) if tempos_entrega else None
    )

    imagens_disponiveis_acervo = len(cenas_filtradas)
    imagens_adquiridas_periodo = sum(
        1
        for c in cenas_filtradas
        if desde is None
        or (_normalizar_utc(c.data_aquisicao) is not None and _normalizar_utc(c.data_aquisicao) >= desde)  # type: ignore[operator]
    )

    kpis = IndicadoresKpisOut(
        total_demandas=total_demandas,
        em_aberto=em_aberto,
        atendidas=atendidas,
        rejeitadas=rejeitadas,
        taxa_atendimento_pct=_percentual(atendidas, total_demandas),
        taxa_aproveitamento_acervo_pct=_percentual(aproveitados, total_demandas),
        duplicidades_evitadas=duplicidades_evitadas,
        tempo_medio_entrega_horas=tempo_medio_entrega_horas,
        imagens_disponiveis_acervo=imagens_disponiveis_acervo,
        imagens_adquiridas_periodo=imagens_adquiridas_periodo,
    )

    # 6. Funil e tempos médios por etapa
    contagem_funil: Counter[str] = Counter()
    for p in pedidos_filtrados:
        etapa = MAPA_STATUS_PARA_FUNIL.get(p.status, EtapaFunilIndicadores.ENTRADA)
        contagem_funil[etapa.value] += 1

    funil = [
        EtapaFunilOut(
            etapa=etapa,
            quantidade=contagem_funil.get(etapa.value, 0),
            percentual=_percentual(contagem_funil.get(etapa.value, 0), total_demandas),
        )
        for etapa in ORDEM_FUNIL
    ]
    tempos_por_etapa = _acumular_tempos_por_etapa(
        pedidos_filtrados,
        is_solicitante=is_solicitante,
    )

    # 7. Distribuição por sensor
    sensor_pedidos: Counter[str] = Counter()
    for p in pedidos_filtrados:
        sensor_pedidos[_familia_sensor_pedido(p)] += 1
    sensor_cenas: Counter[str] = Counter()
    for c in cenas_filtradas:
        sensor_cenas[familia_por_sistema_id.get(c.sistema_espacial_id, "OPTICO")] += 1

    por_sensor = DistribuicaoPorSensorOut(
        SAR=VolumeSensorOut(
            total_pedidos=sensor_pedidos.get("SAR", 0),
            total_cenas=sensor_cenas.get("SAR", 0),
        ),
        OPTICO=VolumeSensorOut(
            total_pedidos=sensor_pedidos.get("OPTICO", 0),
            total_cenas=sensor_cenas.get("OPTICO", 0),
        ),
        COMERCIAL=VolumeSensorOut(
            total_pedidos=sensor_pedidos.get("COMERCIAL", 0),
            total_cenas=sensor_cenas.get("COMERCIAL", 0),
        ),
    )

    # 8. Carga por sistemas espaciais ativos
    cenas_por_sistema: Counter[UUID] = Counter(c.sistema_espacial_id for c in cenas_filtradas)
    pedidos_ativos_por_sistema: Counter[UUID] = Counter(
        p.sistema_espacial_id
        for p in pedidos_filtrados
        if p.sistema_espacial_id is not None and p.status in STATUS_PEDIDO_ABERTOS
    )
    carga_sistemas = [
        CargaSistemaOut(
            codigo=s.codigo,
            nome=s.nome,
            tipo_sensor=s.tipo_sensor,
            cenas_catalogadas=cenas_por_sistema.get(s.id, 0),
            pedidos_ativos=pedidos_ativos_por_sistema.get(s.id, 0),
        )
        for s in sistemas
        if s.ativo
        and (
            sensor == FiltroSensorIndicadores.TODOS
            or familia_por_sistema_id.get(s.id, "OPTICO") == sensor.value
        )
    ]

    # 9. Órgãos demandantes (top 10), prioridades, concorrência e regiões macro
    orgaos_counter: Counter[str] = Counter(
        (p.orgao_demandante or "Não informado").strip() or "Não informado"
        for p in pedidos_filtrados
    )
    orgaos_top = sorted(orgaos_counter.items(), key=lambda item: (-item[1], item[0]))[:10]
    orgaos_demandantes = [
        OrgaoDemandanteOut(
            orgao=orgao,
            total_pedidos=qtd,
            percentual=_percentual(qtd, total_demandas),
        )
        for orgao, qtd in orgaos_top
    ]

    prioridades_counter: Counter[str] = Counter(p.prioridade for p in pedidos_filtrados)
    por_prioridade = DistribuicaoPrioridadeOut(
        CRITICA=prioridades_counter.get(PrioridadePedido.CRITICA.value, 0),
        ALTA=prioridades_counter.get(PrioridadePedido.ALTA.value, 0),
        MEDIA=prioridades_counter.get(PrioridadePedido.MEDIA.value, 0),
        BAIXA=prioridades_counter.get(PrioridadePedido.BAIXA.value, 0),
    )

    pedidos_abertos = [p for p in pedidos_filtrados if p.status in STATUS_PEDIDO_ABERTOS]
    concorrentes_ativos = _contar_concorrentes_ativos(pedidos_abertos)

    regioes_counter: Counter[str] = Counter(
        _extrair_regiao_segura_pedido(p, cenas_visiveis_por_id) for p in pedidos_filtrados
    )
    regioes_top = sorted(regioes_counter.items(), key=lambda item: (-item[1], item[0]))[:10]
    regioes_mais_demandadas = [
        RegiaoDemandadaOut(
            regiao=regiao,
            total_pedidos=qtd,
            percentual=_percentual(qtd, total_demandas),
        )
        for regiao, qtd in regioes_top
    ]

    # 10. Entregas concluídas e integridade SHA-256
    jobs_concluidos = [
        j
        for j in jobs_filtrados
        if j.status == StatusJobEntrega.PRONTO.value
        or (j.status == StatusJobEntrega.EXPIRADO.value and j.concluido_em is not None)
    ]
    total_concluidas = len(jobs_concluidos)
    verificados = sum(
        1 for j in jobs_concluidos if j.sha256_pacote and len(str(j.sha256_pacote).strip()) == 64
    )
    mod_counter: Counter[str] = Counter(j.modo_entrega for j in jobs_concluidos)
    entregas = EntregasIndicadoresOut(
        total_concluidas=total_concluidas,
        integridade_verificada_pct=_percentual(verificados, total_concluidas),
        por_modalidade=EntregasPorModalidadeOut(
            DOWNLOAD_COMPLETO=mod_counter.get(ModoEntrega.DOWNLOAD_COMPLETO.value, 0),
            CLIP_AND_SHIP=mod_counter.get(ModoEntrega.CLIP_AND_SHIP.value, 0),
            SFTP_ASSINCRONO=mod_counter.get(ModoEntrega.SFTP_ASSINCRONO.value, 0),
        ),
    )

    # 11. Rastreabilidade recente
    ultimo_job_por_pedido: dict[UUID, JobEntrega] = {}
    for job in sorted(
        jobs_filtrados,
        key=lambda j: _normalizar_utc(j.criado_em) or datetime.min.replace(tzinfo=timezone.utc),
    ):
        if job.pedido_id is not None:
            ultimo_job_por_pedido[job.pedido_id] = job

    pedidos_ordenados = sorted(
        pedidos_filtrados,
        key=lambda p: (
            _normalizar_utc(p.criado_em) or datetime.min.replace(tzinfo=timezone.utc),
            p.protocolo,
        ),
        reverse=True,
    )[: max(1, min(50, limite_rastreabilidade))]

    rastreabilidade_recente: list[RastreabilidadePedidoOut] = []
    for p in pedidos_ordenados:
        criado_utc = _normalizar_utc(p.criado_em) or agora
        tempo_decorrido = round(max(0.0, (agora - criado_utc).total_seconds() / 3600.0), 2)
        cena_v = cenas_visiveis_por_id.get(p.cena_stac_id) if p.cena_stac_id else None
        cena_resumo = (
            CenaVinculadaResumoOut(id=cena_v.id, codigo=cena_v.stac_id)
            if cena_v is not None
            else None
        )
        ultimo_job = ultimo_job_por_pedido.get(p.id)
        rastreabilidade_recente.append(
            RastreabilidadePedidoOut(
                pedido_id=p.id,
                protocolo=p.protocolo,
                titulo=_titulo_resumido_pedido(p),
                orgao=(p.orgao_demandante or "Não informado").strip() or "Não informado",
                status_atual=StatusPedido(p.status),
                prioridade=PrioridadePedido(p.prioridade),
                tempo_decorrido_horas=tempo_decorrido,
                cena_vinculada=cena_resumo,
                status_integridade_entrega=_status_integridade_pedido(p, ultimo_job),
                marcos_concluidos=_marcos_concluidos_pedido(
                    p,
                    is_solicitante=is_solicitante,
                    cena_visivel=cena_v is not None,
                ),
            )
        )

    # 12. Bloco governanca_seguranca (exclusivo ADMIN)
    governanca_seguranca: GovernancaSegurancaOut | None = None
    if is_admin:
        higiene = await obter_indicadores_higiene_contas(db, settings=settings)

        stmt_alertas = select(AlertaSeguranca)
        if desde is not None:
            stmt_alertas = stmt_alertas.where(AlertaSeguranca.criado_em >= desde)
        alertas_raw = list((await db.execute(stmt_alertas)).scalars().all())
        alertas_periodo = [
            a
            for a in alertas_raw
            if desde is None
            or (_normalizar_utc(a.criado_em) is not None and _normalizar_utc(a.criado_em) >= desde)  # type: ignore[operator]
        ]

        alertas_abertos = sum(1 for a in alertas_periodo if a.status in STATUS_ALERTA_ABERTOS)
        alertas_resolvidos = sum(1 for a in alertas_periodo if a.status in STATUS_ALERTA_RESOLVIDOS)
        sev_counter: Counter[str] = Counter(a.severidade for a in alertas_periodo)
        cat_counter: Counter[str] = Counter(a.categoria_etir for a in alertas_periodo)

        stmt_logs = select(LogAuditoria)
        if desde is not None:
            stmt_logs = stmt_logs.where(LogAuditoria.ocorrido_em >= desde)
        logs_raw = list((await db.execute(stmt_logs)).scalars().all())
        logs_periodo = [
            lg
            for lg in logs_raw
            if desde is None
            or (_normalizar_utc(lg.ocorrido_em) is not None and _normalizar_utc(lg.ocorrido_em) >= desde)  # type: ignore[operator]
        ]
        autorizados = sum(1 for lg in logs_periodo if lg.decisao == DecisaoAuditoria.PERMITIDO.value)
        negados = sum(1 for lg in logs_periodo if lg.decisao == DecisaoAuditoria.NEGADO.value)

        governanca_seguranca = GovernancaSegurancaOut(
            alertas_abertos=alertas_abertos,
            alertas_resolvidos=alertas_resolvidos,
            alertas_por_severidade=AlertasPorSeveridadeOut(
                CRITICA=sev_counter.get(SeveridadeAlerta.CRITICA.value, 0),
                ALTA=sev_counter.get(SeveridadeAlerta.ALTA.value, 0),
                MEDIA=sev_counter.get(SeveridadeAlerta.MEDIA.value, 0),
                BAIXA=sev_counter.get(SeveridadeAlerta.BAIXA.value, 0),
            ),
            alertas_por_categoria=dict(sorted(cat_counter.items())),
            higiene_contas=HigieneContasIndicadoresOut(
                admins_ativos=higiene.admins_ativos_count,
                limite_admins=higiene.limiar_alerta_admins_ativos,
                inativas_mais_90d=higiene.contas_ativas_sem_acesso_90d_count,
                bloqueadas=higiene.por_status_conta.get(StatusConta.BLOQUEADA.value, 0),
            ),
            auditoria_periodo=AuditoriaPeriodoOut(
                total_eventos=len(logs_periodo),
                autorizados=autorizados,
                negados=negados,
            ),
        )

    return IndicadoresResponseOut(
        escopo_perfil=perfil,
        periodo=periodo,
        sensor=sensor,
        gerado_em=agora,
        kpis=kpis,
        funil=funil,
        tempos_por_etapa=tempos_por_etapa,
        por_sensor=por_sensor,
        carga_sistemas=carga_sistemas,
        orgaos_demandantes=orgaos_demandantes,
        por_prioridade=por_prioridade,
        concorrentes_ativos=concorrentes_ativos,
        regioes_mais_demandadas=regioes_mais_demandadas,
        entregas=entregas,
        rastreabilidade_recente=rastreabilidade_recente,
        governanca_seguranca=governanca_seguranca,
    )
