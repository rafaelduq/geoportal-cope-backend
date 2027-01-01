"""Serviço do Console ADMIN: usuários, higiene, sistemas dinâmicos, reclassificação e health."""

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import (
    ConflitoIntegridadeAdminError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
)
from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import JobEntrega, StatusJobEntrega
from app.models.pedido_imageamento import PedidoImageamento
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import (
    EscopoDescobertaRestrita,
    PerfilUsuario,
    StatusConta,
    Usuario,
)
from app.schemas.admin import (
    AlterarStatusContaIn,
    CenaAdminOut,
    HealthDetalhadoAdminOut,
    HigieneContasOut,
    ListaCenasAdminOut,
    ListaUsuariosAdminOut,
    ReclassificarCenaIn,
    ReclassificarCenaOut,
    RemocaoSistemaOut,
    SistemaEspacialAdminOut,
    SistemaEspacialUpdateIn,
    UsuarioAdminCreateIn,
    UsuarioAdminOut,
    UsuarioAdminUpdateIn,
)
from app.schemas.sistema_espacial import SistemaEspacialCreate
from app.services.audit_service import (
    registrar_alerta_seguranca,
    registrar_evento_auditoria,
)
from app.services.connectors.base import SpaceSystemConnector
from app.services.geo_sanitizer import validar_texto_livre_seguro
from app.services.storage_service import (
    BucketRole,
    StorageBackend,
    resolver_nome_bucket,
    validar_segregacao_bucket,
)


def _normalizar_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _serializar_usuario_admin(
    usuario: Usuario,
    *,
    agora: datetime,
    limiar_inatividade_dias: int,
) -> UsuarioAdminOut:
    ultimo = _normalizar_utc(getattr(usuario, "ultimo_acesso_em", None))
    referencia = ultimo or _normalizar_utc(getattr(usuario, "criado_em", agora)) or agora
    dias_sem_acesso = max(0, (agora - referencia).days)
    inativo_por_tempo = dias_sem_acesso >= limiar_inatividade_dias
    return UsuarioAdminOut(
        id=usuario.id,
        email=usuario.email,
        nome=usuario.nome,
        organizacao=usuario.organizacao,
        perfil=PerfilUsuario(usuario.perfil),
        status_conta=StatusConta(usuario.status_conta),
        escopo_descoberta_restrita=EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita),
        cenas_restritas_autorizadas_ids=[
            UUID(str(i)) for i in (usuario.cenas_restritas_autorizadas_ids or ())
        ],
        oidc_subject=usuario.oidc_subject,
        ultimo_acesso_em=ultimo,
        criado_em=usuario.criado_em,
        atualizado_em=usuario.atualizado_em,
        dias_sem_acesso=dias_sem_acesso,
        inativo_por_tempo=inativo_por_tempo,
    )


async def _contar_admins_ativos(db: AsyncSession) -> int:
    stmt = select(func.count(Usuario.id)).where(
        Usuario.perfil == PerfilUsuario.ADMIN.value,
        Usuario.status_conta == StatusConta.ATIVA.value,
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def listar_usuarios_admin(
    db: AsyncSession,
    *,
    settings: Settings,
    perfil: PerfilUsuario | None = None,
    status_conta: StatusConta | None = None,
    busca: str | None = None,
    apenas_inativas_higiene: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> ListaUsuariosAdminOut:
    agora = datetime.now(timezone.utc)
    limite_data = agora - timedelta(days=max(1, settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD))

    stmt = select(Usuario)
    if perfil is not None:
        stmt = stmt.where(Usuario.perfil == perfil.value)
    if status_conta is not None:
        stmt = stmt.where(Usuario.status_conta == status_conta.value)
    if busca and busca.strip():
        termo = f"%{busca.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Usuario.email).like(termo),
                func.lower(Usuario.nome).like(termo),
                func.lower(Usuario.organizacao).like(termo),
            )
        )
    if apenas_inativas_higiene:
        stmt = stmt.where(
            or_(
                Usuario.status_conta == StatusConta.INATIVA.value,
                Usuario.ultimo_acesso_em < limite_data,
                (Usuario.ultimo_acesso_em.is_(None)) & (Usuario.criado_em < limite_data),
            )
        )

    stmt = stmt.order_by(Usuario.email.asc())
    todos = list((await db.execute(stmt)).scalars().all())
    # Filtro complementar caso a sessão de testes seja em memória
    if apenas_inativas_higiene:
        todos = [
            u
            for u in todos
            if u.status_conta == StatusConta.INATIVA.value
            or (
                (_normalizar_utc(u.ultimo_acesso_em) or _normalizar_utc(u.criado_em) or agora)
                < limite_data
            )
        ]

    total = len(todos)
    pagina = todos[offset : offset + limit]
    return ListaUsuariosAdminOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=[
            _serializar_usuario_admin(
                u,
                agora=agora,
                limiar_inatividade_dias=settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD,
            )
            for u in pagina
        ],
    )


async def criar_usuario_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    payload: UsuarioAdminCreateIn,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> UsuarioAdminOut:
    email = validar_texto_livre_seguro(payload.email, "email").lower()
    if "@" not in email:
        raise RequisicaoInvalidaError("E-mail inválido.")
    nome = validar_texto_livre_seguro(payload.nome, "nome")
    organizacao = validar_texto_livre_seguro(payload.organizacao, "organizacao")

    if payload.perfil == PerfilUsuario.ADMIN and payload.cenas_restritas_autorizadas_ids:
        raise RequisicaoInvalidaError(
            "Segregação de funções: usuários ADMIN não podem receber autorização nominal para cenas RESTRITA."
        )

    existente = (
        await db.execute(select(Usuario).where(Usuario.email == email))
    ).scalar_one_or_none()
    if existente is not None:
        raise ConflitoIntegridadeAdminError(f"Já existe uma conta cadastrada com o e-mail '{email}'.")

    agora = datetime.now(timezone.utc)
    usuario = Usuario(
        id=uuid4(),
        email=email,
        nome=nome,
        organizacao=organizacao,
        perfil=payload.perfil.value,
        status_conta=payload.status_conta.value,
        escopo_descoberta_restrita=payload.escopo_descoberta_restrita.value,
        cenas_restritas_autorizadas_ids=list(payload.cenas_restritas_autorizadas_ids),
        oidc_subject=payload.oidc_subject.strip() if payload.oidc_subject else None,
        ultimo_acesso_em=None,
        criado_em=agora,
        atualizado_em=agora,
    )
    db.add(usuario)
    await db.flush()

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_USUARIO_CRIAR",
        recurso_tipo="USUARIO",
        recurso_id=str(usuario.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="USUARIO_CRIADO",
        detalhes={
            "email": usuario.email,
            "perfil": usuario.perfil,
            "status_conta": usuario.status_conta,
        },
    )
    await db.commit()
    return _serializar_usuario_admin(
        usuario,
        agora=agora,
        limiar_inatividade_dias=settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD,
    )


async def atualizar_usuario_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    usuario_id: UUID,
    payload: UsuarioAdminUpdateIn,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> UsuarioAdminOut:
    alvo = (await db.execute(select(Usuario).where(Usuario.id == usuario_id))).scalar_one_or_none()
    if alvo is None:
        raise RecursoNaoEncontradoError("Usuário não encontrado.")

    novo_perfil = payload.perfil.value if payload.perfil is not None else alvo.perfil
    if (
        alvo.perfil == PerfilUsuario.ADMIN.value
        and alvo.status_conta == StatusConta.ATIVA.value
        and novo_perfil != PerfilUsuario.ADMIN.value
    ):
        admins_ativos = await _contar_admins_ativos(db)
        if admins_ativos <= 1:
            await registrar_evento_auditoria(
                db,
                correlation_id=correlation_id,
                usuario_id=admin_ator.id,
                perfil_snapshot=admin_ator.perfil,
                status_conta_snapshot=admin_ator.status_conta,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="ADMIN_USUARIO_ATUALIZAR",
                recurso_tipo="USUARIO",
                recurso_id=str(alvo.id),
                decisao=DecisaoAuditoria.NEGADO,
                motivo_codigo="ULTIMO_ADMIN_ATIVO",
            )
            await db.commit()
            raise ConflitoIntegridadeAdminError(
                "Operação bloqueada: não é permitido rebaixar o perfil do último ADMIN ativo."
            )

    if novo_perfil == PerfilUsuario.ADMIN.value and payload.cenas_restritas_autorizadas_ids:
        raise RequisicaoInvalidaError(
            "Segregação de funções: usuários ADMIN não podem receber cenas RESTRITA autorizadas."
        )

    if payload.nome is not None:
        alvo.nome = validar_texto_livre_seguro(payload.nome, "nome")
    if payload.organizacao is not None:
        alvo.organizacao = validar_texto_livre_seguro(payload.organizacao, "organizacao")
    if payload.perfil is not None:
        alvo.perfil = payload.perfil.value
        if alvo.perfil == PerfilUsuario.ADMIN.value:
            alvo.cenas_restritas_autorizadas_ids = []
    if payload.escopo_descoberta_restrita is not None:
        alvo.escopo_descoberta_restrita = payload.escopo_descoberta_restrita.value
    if payload.cenas_restritas_autorizadas_ids is not None:
        alvo.cenas_restritas_autorizadas_ids = list(payload.cenas_restritas_autorizadas_ids)
    if payload.oidc_subject is not None:
        alvo.oidc_subject = payload.oidc_subject.strip() or None

    agora = datetime.now(timezone.utc)
    alvo.atualizado_em = agora

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_USUARIO_ATUALIZAR",
        recurso_tipo="USUARIO",
        recurso_id=str(alvo.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="USUARIO_ATUALIZADO",
        detalhes={"perfil_novo": alvo.perfil, "email": alvo.email},
    )
    await db.commit()
    return _serializar_usuario_admin(
        alvo,
        agora=agora,
        limiar_inatividade_dias=settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD,
    )


async def alterar_status_conta_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    usuario_id: UUID,
    payload: AlterarStatusContaIn,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> UsuarioAdminOut:
    motivo = validar_texto_livre_seguro(payload.motivo, "motivo")
    if len(motivo) < 10:
        raise RequisicaoInvalidaError(
            "Informe um motivo com ao menos 10 caracteres para alterar o status da conta."
        )

    alvo = (await db.execute(select(Usuario).where(Usuario.id == usuario_id))).scalar_one_or_none()
    if alvo is None:
        raise RecursoNaoEncontradoError("Usuário não encontrado.")

    status_anterior = alvo.status_conta
    if (
        alvo.perfil == PerfilUsuario.ADMIN.value
        and status_anterior == StatusConta.ATIVA.value
        and payload.novo_status != StatusConta.ATIVA
    ):
        admins_ativos = await _contar_admins_ativos(db)
        if admins_ativos <= 1:
            await registrar_evento_auditoria(
                db,
                correlation_id=correlation_id,
                usuario_id=admin_ator.id,
                perfil_snapshot=admin_ator.perfil,
                status_conta_snapshot=admin_ator.status_conta,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="ADMIN_USUARIO_ALTERAR_STATUS",
                recurso_tipo="USUARIO",
                recurso_id=str(alvo.id),
                decisao=DecisaoAuditoria.NEGADO,
                motivo_codigo="ULTIMO_ADMIN_ATIVO",
                detalhes={"novo_status_tentado": payload.novo_status.value},
            )
            await db.commit()
            raise ConflitoIntegridadeAdminError(
                "Operação bloqueada: não é permitido bloquear ou inativar o último ADMIN ativo."
            )

    agora = datetime.now(timezone.utc)
    alvo.status_conta = payload.novo_status.value
    alvo.atualizado_em = agora

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_USUARIO_ALTERAR_STATUS",
        recurso_tipo="USUARIO",
        recurso_id=str(alvo.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=f"STATUS_{payload.novo_status.value}",
        detalhes={
            "email": alvo.email,
            "status_anterior": status_anterior,
            "status_novo": alvo.status_conta,
            "motivo": motivo,
        },
    )
    await db.commit()
    return _serializar_usuario_admin(
        alvo,
        agora=agora,
        limiar_inatividade_dias=settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD,
    )


async def remover_usuario_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    usuario_id: UUID,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> dict[str, Any]:
    alvo = (await db.execute(select(Usuario).where(Usuario.id == usuario_id))).scalar_one_or_none()
    if alvo is None:
        raise RecursoNaoEncontradoError("Usuário não encontrado.")

    if alvo.id == admin_ator.id:
        raise ConflitoIntegridadeAdminError(
            "Operação bloqueada: o administrador autenticado não pode excluir a própria conta."
        )

    if alvo.perfil == PerfilUsuario.ADMIN.value and alvo.status_conta == StatusConta.ATIVA.value:
        admins_ativos = await _contar_admins_ativos(db)
        if admins_ativos <= 1:
            raise ConflitoIntegridadeAdminError(
                "Operação bloqueada: não é permitido remover o último ADMIN ativo."
            )

    pedidos_count = int(
        (
            await db.execute(
                select(func.count(PedidoImageamento.id)).where(
                    PedidoImageamento.solicitante_id == alvo.id
                )
            )
        ).scalar_one()
        or 0
    )
    jobs_count = int(
        (
            await db.execute(
                select(func.count(JobEntrega.id)).where(JobEntrega.solicitante_id == alvo.id)
            )
        ).scalar_one()
        or 0
    )
    if (pedidos_count + jobs_count) > 0:
        raise ConflitoIntegridadeAdminError(
            f"Remoção física bloqueada para preservar a integridade referencial: "
            f"a conta possui {pedidos_count} pedido(s) e {jobs_count} entrega(s) vinculada(s). "
            f"Utilize o bloqueio ou a inativação segura."
        )

    email_removido = alvo.email
    await db.delete(alvo)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_USUARIO_REMOVER",
        recurso_tipo="USUARIO",
        recurso_id=str(usuario_id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="USUARIO_REMOVIDO",
        detalhes={"email": email_removido},
    )
    await db.commit()
    return {
        "usuario_id": str(usuario_id),
        "email": email_removido,
        "removido": True,
        "mensagem": "Conta de usuário removida com registro em auditoria.",
    }


async def obter_indicadores_higiene_contas(
    db: AsyncSession,
    *,
    settings: Settings,
) -> HigieneContasOut:
    agora = datetime.now(timezone.utc)
    limiar_dias = max(1, int(settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD))
    limiar_admins = max(1, int(settings.ADMIN_ACTIVE_ALERT_THRESHOLD))

    usuarios = list((await db.execute(select(Usuario).order_by(Usuario.email.asc()))).scalars().all())
    por_perfil = {p.value: 0 for p in PerfilUsuario}
    por_status = {s.value: 0 for s in StatusConta}
    admins_ativos = 0
    inativas_ou_bloqueadas = 0
    ativas_sem_acesso_90d: list[UsuarioAdminOut] = []

    for u in usuarios:
        por_perfil[u.perfil] = por_perfil.get(u.perfil, 0) + 1
        por_status[u.status_conta] = por_status.get(u.status_conta, 0) + 1
        if u.perfil == PerfilUsuario.ADMIN.value and u.status_conta == StatusConta.ATIVA.value:
            admins_ativos += 1
        if u.status_conta != StatusConta.ATIVA.value:
            inativas_ou_bloqueadas += 1
        else:
            serializado = _serializar_usuario_admin(
                u,
                agora=agora,
                limiar_inatividade_dias=limiar_dias,
            )
            if serializado.inativo_por_tempo:
                ativas_sem_acesso_90d.append(serializado)

    alerta_excesso_admins = admins_ativos > limiar_admins
    recomendacoes: list[str] = []
    if alerta_excesso_admins:
        recomendacoes.append(
            f"Há {admins_ativos} contas ADMIN ativas (acima do limite recomendado de {limiar_admins}). "
            "Revise privilégios administrativos."
        )
    if ativas_sem_acesso_90d:
        recomendacoes.append(
            f"Há {len(ativas_sem_acesso_90d)} conta(s) ATIVA(s) sem acesso há {limiar_dias} dias ou mais. "
            "Avalie inativação preventiva."
        )
    if not recomendacoes:
        recomendacoes.append("Nenhum desvio de higiene de contas detectado no momento.")

    return HigieneContasOut(
        total_usuarios=len(usuarios),
        por_perfil=por_perfil,
        por_status_conta=por_status,
        admins_ativos_count=admins_ativos,
        limiar_alerta_admins_ativos=limiar_admins,
        alerta_excesso_admins_ativos=alerta_excesso_admins,
        limiar_inatividade_dias=limiar_dias,
        contas_ativas_sem_acesso_90d_count=len(ativas_sem_acesso_90d),
        contas_ativas_inativas_90d=ativas_sem_acesso_90d,
        contas_inativas_ou_bloqueadas_count=inativas_ou_bloqueadas,
        recomendacoes_governanca_ptbr=recomendacoes,
    )


async def _contar_vinculos_sistema(db: AsyncSession, sistema_id: UUID) -> tuple[int, int]:
    cenas_count = int(
        (
            await db.execute(
                select(func.count(CenaStac.id)).where(CenaStac.sistema_espacial_id == sistema_id)
            )
        ).scalar_one()
        or 0
    )
    pedidos_count = int(
        (
            await db.execute(
                select(func.count(PedidoImageamento.id)).where(
                    PedidoImageamento.sistema_espacial_id == sistema_id
                )
            )
        ).scalar_one()
        or 0
    )
    return cenas_count, pedidos_count


async def listar_sistemas_admin(db: AsyncSession) -> list[SistemaEspacialAdminOut]:
    sistemas = list(
        (await db.execute(select(SistemaEspacial).order_by(SistemaEspacial.codigo.asc())))
        .scalars()
        .all()
    )
    resultado: list[SistemaEspacialAdminOut] = []
    for s in sistemas:
        cenas_v, pedidos_v = await _contar_vinculos_sistema(db, s.id)
        resultado.append(
            SistemaEspacialAdminOut(
                id=s.id,
                codigo=s.codigo,
                nome=s.nome,
                tipo_sensor=s.tipo_sensor,
                operador=s.operador,
                polarizacoes_bandas_suportadas=list(s.polarizacoes_bandas_suportadas or []),
                resolucao_espacial_m=s.resolucao_espacial_m,
                suporta_nova_coleta=s.suporta_nova_coleta,
                conector_chave=s.conector_chave,
                ativo=s.ativo,
                criado_em=s.criado_em,
                parametros_conector=dict(s.parametros_conector or {}),
                atualizado_em=s.atualizado_em,
                cenas_vinculadas=cenas_v,
                pedidos_vinculados=pedidos_v,
            )
        )
    return resultado


async def criar_sistema_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    payload: SistemaEspacialCreate,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> SistemaEspacialAdminOut:
    codigo = validar_texto_livre_seguro(payload.codigo, "codigo").upper()
    existente = (
        await db.execute(select(SistemaEspacial).where(SistemaEspacial.codigo == codigo))
    ).scalar_one_or_none()
    if existente is not None:
        raise ConflitoIntegridadeAdminError(
            f"Já existe um sistema espacial cadastrado com o código '{codigo}'."
        )

    agora = datetime.now(timezone.utc)
    sistema = SistemaEspacial(
        id=uuid4(),
        codigo=codigo,
        nome=validar_texto_livre_seguro(payload.nome, "nome"),
        tipo_sensor=validar_texto_livre_seguro(payload.tipo_sensor, "tipo_sensor").upper(),
        operador=validar_texto_livre_seguro(payload.operador, "operador"),
        polarizacoes_bandas_suportadas=[
            p.strip().upper() for p in payload.polarizacoes_bandas_suportadas if p.strip()
        ],
        resolucao_espacial_m=payload.resolucao_espacial_m,
        suporta_nova_coleta=payload.suporta_nova_coleta,
        conector_chave=validar_texto_livre_seguro(payload.conector_chave, "conector_chave").lower(),
        parametros_conector=dict(payload.parametros_conector or {}),
        ativo=payload.ativo,
        criado_em=agora,
        atualizado_em=agora,
    )
    db.add(sistema)
    await db.flush()

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_SISTEMA_CRIAR",
        recurso_tipo="SISTEMA_ESPACIAL",
        recurso_id=str(sistema.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="SISTEMA_CRIADO",
        detalhes={"codigo": sistema.codigo, "tipo_sensor": sistema.tipo_sensor},
    )
    await db.commit()
    return SistemaEspacialAdminOut(
        id=sistema.id,
        codigo=sistema.codigo,
        nome=sistema.nome,
        tipo_sensor=sistema.tipo_sensor,
        operador=sistema.operador,
        polarizacoes_bandas_suportadas=list(sistema.polarizacoes_bandas_suportadas or []),
        resolucao_espacial_m=sistema.resolucao_espacial_m,
        suporta_nova_coleta=sistema.suporta_nova_coleta,
        conector_chave=sistema.conector_chave,
        ativo=sistema.ativo,
        criado_em=sistema.criado_em,
        parametros_conector=dict(sistema.parametros_conector or {}),
        atualizado_em=sistema.atualizado_em,
        cenas_vinculadas=0,
        pedidos_vinculados=0,
    )


async def atualizar_sistema_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    sistema_id: UUID,
    payload: SistemaEspacialUpdateIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> SistemaEspacialAdminOut:
    sistema = (
        await db.execute(select(SistemaEspacial).where(SistemaEspacial.id == sistema_id))
    ).scalar_one_or_none()
    if sistema is None:
        raise RecursoNaoEncontradoError("Sistema espacial não encontrado.")

    if payload.nome is not None:
        sistema.nome = validar_texto_livre_seguro(payload.nome, "nome")
    if payload.tipo_sensor is not None:
        sistema.tipo_sensor = validar_texto_livre_seguro(payload.tipo_sensor, "tipo_sensor").upper()
    if payload.operador is not None:
        sistema.operador = validar_texto_livre_seguro(payload.operador, "operador")
    if payload.polarizacoes_bandas_suportadas is not None:
        sistema.polarizacoes_bandas_suportadas = [
            p.strip().upper() for p in payload.polarizacoes_bandas_suportadas if p.strip()
        ]
    if payload.resolucao_espacial_m is not None:
        sistema.resolucao_espacial_m = payload.resolucao_espacial_m
    if payload.suporta_nova_coleta is not None:
        sistema.suporta_nova_coleta = payload.suporta_nova_coleta
    if payload.conector_chave is not None:
        sistema.conector_chave = validar_texto_livre_seguro(
            payload.conector_chave, "conector_chave"
        ).lower()
    if payload.parametros_conector is not None:
        sistema.parametros_conector = dict(payload.parametros_conector)
    if payload.ativo is not None:
        sistema.ativo = payload.ativo

    sistema.atualizado_em = datetime.now(timezone.utc)
    cenas_v, pedidos_v = await _contar_vinculos_sistema(db, sistema.id)

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_SISTEMA_ATUALIZAR",
        recurso_tipo="SISTEMA_ESPACIAL",
        recurso_id=str(sistema.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="SISTEMA_ATUALIZADO",
        detalhes={"codigo": sistema.codigo, "ativo": sistema.ativo},
    )
    await db.commit()
    return SistemaEspacialAdminOut(
        id=sistema.id,
        codigo=sistema.codigo,
        nome=sistema.nome,
        tipo_sensor=sistema.tipo_sensor,
        operador=sistema.operador,
        polarizacoes_bandas_suportadas=list(sistema.polarizacoes_bandas_suportadas or []),
        resolucao_espacial_m=sistema.resolucao_espacial_m,
        suporta_nova_coleta=sistema.suporta_nova_coleta,
        conector_chave=sistema.conector_chave,
        ativo=sistema.ativo,
        criado_em=sistema.criado_em,
        parametros_conector=dict(sistema.parametros_conector or {}),
        atualizado_em=sistema.atualizado_em,
        cenas_vinculadas=cenas_v,
        pedidos_vinculados=pedidos_v,
    )


async def remover_ou_inativar_sistema_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    sistema_id: UUID,
    inativar_se_vinculado: bool,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> RemocaoSistemaOut:
    sistema = (
        await db.execute(select(SistemaEspacial).where(SistemaEspacial.id == sistema_id))
    ).scalar_one_or_none()
    if sistema is None:
        raise RecursoNaoEncontradoError("Sistema espacial não encontrado.")

    cenas_v, pedidos_v = await _contar_vinculos_sistema(db, sistema.id)
    if (cenas_v + pedidos_v) > 0:
        if not inativar_se_vinculado:
            raise ConflitoIntegridadeAdminError(
                f"Remoção física bloqueada: o sistema '{sistema.codigo}' possui "
                f"{cenas_v} cena(s) e {pedidos_v} pedido(s) vinculado(s). "
                "Informe '?inativar_se_vinculado=true' para realizar inativação segura."
            )
        sistema.ativo = False
        sistema.atualizado_em = datetime.now(timezone.utc)
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=admin_ator.id,
            perfil_snapshot=admin_ator.perfil,
            status_conta_snapshot=admin_ator.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ADMIN_SISTEMA_INATIVAR",
            recurso_tipo="SISTEMA_ESPACIAL",
            recurso_id=str(sistema.id),
            decisao=DecisaoAuditoria.PERMITIDO,
            motivo_codigo="SISTEMA_INATIVADO_POR_VINCULO",
            detalhes={"codigo": sistema.codigo, "cenas": cenas_v, "pedidos": pedidos_v},
        )
        await db.commit()
        return RemocaoSistemaOut(
            sistema_id=sistema.id,
            codigo=sistema.codigo,
            acao_executada="INATIVADO_POR_VINCULO",
            ativo=False,
            mensagem=(
                f"Sistema '{sistema.codigo}' inativado com segurança "
                f"({cenas_v} cena(s) e {pedidos_v} pedido(s) preservados)."
            ),
        )

    codigo = sistema.codigo
    await db.delete(sistema)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=admin_ator.id,
        perfil_snapshot=admin_ator.perfil,
        status_conta_snapshot=admin_ator.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="ADMIN_SISTEMA_REMOVER",
        recurso_tipo="SISTEMA_ESPACIAL",
        recurso_id=str(sistema_id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="SISTEMA_REMOVIDO",
        detalhes={"codigo": codigo},
    )
    await db.commit()
    return RemocaoSistemaOut(
        sistema_id=sistema_id,
        codigo=codigo,
        acao_executada="REMOVIDO_FISICAMENTE",
        ativo=False,
        mensagem=f"Sistema espacial '{codigo}' removido fisicamente.",
    )


async def listar_cenas_admin(
    db: AsyncSession,
    *,
    classificacao: ClassificacaoCena | None = None,
    sistema_codigo: str | None = None,
    busca: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ListaCenasAdminOut:
    """Lista cenas de forma sanitizada para governança e reclassificação no Console ADMIN."""
    sistemas = list((await db.execute(select(SistemaEspacial))).scalars().all())
    mapa_sistemas = {s.id: s for s in sistemas}

    stmt = select(CenaStac).order_by(CenaStac.data_aquisicao.desc(), CenaStac.id.asc())
    cenas = list((await db.execute(stmt)).scalars().all())

    sistema_filtro = sistema_codigo.strip().upper() if sistema_codigo and sistema_codigo.strip() else None
    busca_filtro = busca.strip().lower() if busca and busca.strip() else None

    itens_filtrados: list[CenaAdminOut] = []
    for cena in cenas:
        if classificacao is not None and cena.classificacao != classificacao.value:
            continue
        sis = mapa_sistemas.get(cena.sistema_espacial_id) or getattr(cena, "sistema_espacial", None)
        cod_sis = getattr(sis, "codigo", None) if sis is not None else None
        tipo_sensor = getattr(sis, "tipo_sensor", None) if sis is not None else None
        if sistema_filtro and (cod_sis or "").upper() != sistema_filtro:
            continue
        if busca_filtro:
            haystack = f"{cena.stac_id} {cena.origem_restricao or ''} {cod_sis or ''}".lower()
            if busca_filtro not in haystack:
                continue
        itens_filtrados.append(
            CenaAdminOut(
                id=cena.id,
                stac_id=cena.stac_id,
                sistema_espacial_id=cena.sistema_espacial_id,
                sistema_espacial_codigo=cod_sis,
                tipo_sensor=tipo_sensor,
                data_aquisicao=cena.data_aquisicao,
                classificacao=ClassificacaoCena(cena.classificacao),
                origem_restricao=cena.origem_restricao,
                cog_bucket=cena.cog_bucket,
                polarizacoes_disponiveis=list(cena.polarizacoes_disponiveis or []),
                tamanho_estimado_mb=cena.tamanho_estimado_mb,
                criado_em=cena.criado_em,
                atualizado_em=cena.atualizado_em,
            )
        )

    total = len(itens_filtrados)
    pagina = itens_filtrados[offset : offset + limit]
    return ListaCenasAdminOut(total=total, limit=limit, offset=offset, itens=pagina)


async def reclassificar_cena_admin(
    db: AsyncSession,
    *,
    admin_ator: Usuario,
    cena_id: UUID,
    payload: ReclassificarCenaIn,
    storage: StorageBackend,
    settings: Settings,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> ReclassificarCenaOut:
    motivo = validar_texto_livre_seguro(payload.motivo, "motivo")
    if len(motivo) < 10:
        raise RequisicaoInvalidaError(
            "A reclassificação exige um motivo com ao menos 10 caracteres."
        )

    nova_classif = payload.nova_classificacao
    if nova_classif == ClassificacaoCena.RESTRITA:
        origem_limpa = validar_texto_livre_seguro(payload.origem_restricao or "", "origem_restricao")
        if not origem_limpa:
            raise RequisicaoInvalidaError(
                "Ao reclassificar uma cena para RESTRITA, o campo 'origem_restricao' é obrigatório."
            )
    else:
        origem_limpa = None

    cena = (
        await db.execute(
            select(CenaStac).where(CenaStac.id == cena_id).with_for_update(of=CenaStac)
        )
    ).scalar_one_or_none()
    if cena is None:
        raise RecursoNaoEncontradoError("Cena não encontrada.")

    classif_anterior = ClassificacaoCena(cena.classificacao)
    if classif_anterior == nova_classif:
        raise ConflitoIntegridadeAdminError(
            f"A cena '{cena.stac_id}' já possui classificação '{nova_classif.value}'."
        )

    bucket_anterior = cena.cog_bucket
    role_origem = validar_segregacao_bucket(classif_anterior, bucket_anterior, settings)
    role_destino = (
        BucketRole.COG_RESTRITA
        if nova_classif == ClassificacaoCena.RESTRITA
        else BucketRole.COG_ABERTA
    )
    bucket_novo = resolver_nome_bucket(role_destino, settings)

    cog_movido = False
    thumb_movido = False
    await storage.mover_objeto_cog(
        role_origem=role_origem,
        role_destino=role_destino,
        chave=cena.cog_key,
    )
    cog_movido = True

    try:
        if cena.thumbnail_key:
            try:
                await storage.mover_objeto_cog(
                    role_origem=role_origem,
                    role_destino=role_destino,
                    chave=cena.thumbnail_key,
                )
                thumb_movido = True
            except RecursoNaoEncontradoError:
                pass

        agora = datetime.now(timezone.utc)
        cena.classificacao = nova_classif.value
        cena.origem_restricao = origem_limpa
        cena.cog_bucket = bucket_novo
        cena.atualizado_em = agora

        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=admin_ator.id,
            perfil_snapshot=admin_ator.perfil,
            status_conta_snapshot=admin_ator.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ADMIN_CENA_RECLASSIFICAR",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena.id),
            classificacao_recurso=nova_classif.value,
            decisao=DecisaoAuditoria.PERMITIDO,
            motivo_codigo="TROCA_CLASSIFICACAO",
            detalhes={
                "stac_id": cena.stac_id,
                "classificacao_anterior": classif_anterior.value,
                "classificacao_nova": nova_classif.value,
                "bucket_anterior": bucket_anterior,
                "bucket_novo": bucket_novo,
                "motivo": motivo,
            },
        )
        alerta = await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="TROCA_CLASSIFICACAO",
            usuario_id=admin_ator.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Cena '{cena.stac_id}' reclassificada de {classif_anterior.value} para "
                f"{nova_classif.value} por {admin_ator.email} "
                f"(movida de {bucket_anterior} para {bucket_novo})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={
                "cena_id": str(cena.id),
                "stac_id": cena.stac_id,
                "classificacao_anterior": classif_anterior.value,
                "classificacao_nova": nova_classif.value,
                "bucket_anterior": bucket_anterior,
                "bucket_novo": bucket_novo,
                "motivo": motivo,
            },
        )
        await db.commit()
    except Exception:
        # Compensação: reverte objetos no storage caso a persistência SQL falhe
        if thumb_movido and cena.thumbnail_key:
            try:
                await storage.mover_objeto_cog(
                    role_origem=role_destino,
                    role_destino=role_origem,
                    chave=cena.thumbnail_key,
                )
            except Exception:
                pass
        if cog_movido:
            try:
                await storage.mover_objeto_cog(
                    role_origem=role_destino,
                    role_destino=role_origem,
                    chave=cena.cog_key,
                )
            except Exception:
                pass
        raise

    return ReclassificarCenaOut(
        cena_id=cena.id,
        stac_id=cena.stac_id,
        classificacao_anterior=classif_anterior,
        classificacao_nova=nova_classif,
        origem_restricao=origem_limpa,
        bucket_anterior=bucket_anterior,
        bucket_novo=bucket_novo,
        motivo=motivo,
        alerta_codigo_incidente=alerta.codigo_incidente,
        reclassificado_em_utc=agora,
    )


async def obter_health_detalhado_admin(
    db: AsyncSession,
    *,
    settings: Settings,
    storage: StorageBackend,
    conector: SpaceSystemConnector,
) -> HealthDetalhadoAdminOut:
    """Agrega observabilidade sanitizada sem expor segredos ou URIs internas."""
    status_conector = await conector.verificar_disponibilidade()
    status_storage = await storage.verificar_saude()

    banco_ok = True
    postgis_versao = "indisponivel"
    try:
        resp_pg = await db.execute(text("SELECT PostGIS_Version()"))
        postgis_versao = str(resp_pg.scalar_one())
    except Exception:
        banco_ok = False

    usuarios = list((await db.execute(select(Usuario))).scalars().all())
    sistemas = list((await db.execute(select(SistemaEspacial))).scalars().all())
    cenas = list((await db.execute(select(CenaStac))).scalars().all())
    pedidos_total = int((await db.execute(select(func.count(PedidoImageamento.id)))).scalar_one() or 0)
    logs_total = int((await db.execute(select(func.count(LogAuditoria.id)))).scalar_one() or 0)
    jobs = list((await db.execute(select(JobEntrega))).scalars().all())
    alertas = list((await db.execute(select(AlertaSeguranca))).scalars().all())

    jobs_por_status = {st.value: 0 for st in StatusJobEntrega}
    for j in jobs:
        jobs_por_status[j.status] = jobs_por_status.get(j.status, 0) + 1

    alertas_abertos = {sev.value: 0 for sev in SeveridadeAlerta}
    for a in alertas:
        if a.status in {StatusAlerta.ABERTO.value, StatusAlerta.EM_ANALISE.value}:
            alertas_abertos[a.severidade] = alertas_abertos.get(a.severidade, 0) + 1

    higiene = await obter_indicadores_higiene_contas(db, settings=settings)

    return HealthDetalhadoAdminOut(
        status="ok" if (banco_ok and status_conector.disponivel and status_storage.get("disponivel")) else "degradado",
        verificado_em_utc=datetime.now(timezone.utc),
        modos_operacao={
            "ambiente": settings.APP_ENV,
            "auth_mode": settings.AUTH_MODE,
            "storage_mode": settings.S3_STORAGE_MODE,
            "titiler_mode": settings.TITILER_MODE,
            "operational_connector_mode": settings.OPERATIONAL_CONNECTOR_MODE,
            "delivery_executor_mode": settings.DELIVERY_EXECUTOR_MODE,
        },
        componentes={
            "banco_postgis": {"disponivel": banco_ok, "versao": postgis_versao},
            "conector_zona3": status_conector.model_dump(),
            "storage_s3": status_storage,
        },
        entidades={
            "usuarios_total": len(usuarios),
            "sistemas_ativos": sum(1 for s in sistemas if s.ativo),
            "sistemas_inativos": sum(1 for s in sistemas if not s.ativo),
            "cenas_abertas": sum(1 for c in cenas if c.classificacao == ClassificacaoCena.ABERTA.value),
            "cenas_restritas": sum(1 for c in cenas if c.classificacao == ClassificacaoCena.RESTRITA.value),
            "pedidos_total": pedidos_total,
            "logs_auditoria_total": logs_total,
            "jobs_entrega_total": len(jobs),
            "alertas_total": len(alertas),
        },
        jobs_entrega_por_status=jobs_por_status,
        alertas_abertos_por_severidade=alertas_abertos,
        resumo_higiene_contas={
            "admins_ativos_count": higiene.admins_ativos_count,
            "alerta_excesso_admins_ativos": higiene.alerta_excesso_admins_ativos,
            "contas_ativas_sem_acesso_90d_count": higiene.contas_ativas_sem_acesso_90d_count,
            "contas_inativas_ou_bloqueadas_count": higiene.contas_inativas_ou_bloqueadas_count,
        },
    )
