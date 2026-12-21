"""Testes de integração HTTP contra PostGIS real (com skip explícito se banco offline)."""

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.main import app
from app.models.auditoria import AlertaSeguranca
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.usuario import Usuario


async def _obter_usuario_por_email(db: AsyncSession, email: str) -> Usuario:
    return (await db.execute(select(Usuario).where(Usuario.email == email))).scalar_one()


async def test_healthcheck_e_autenticacao_fail_closed(
    api_client: httpx.AsyncClient,
    postgis_session: AsyncSession,
) -> None:
    r_health = await api_client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["banco_postgis"] == "ok"

    r_sem_auth = await api_client.get("/api/v1/auth/me")
    assert r_sem_auth.status_code == 401

    inativo = await _obter_usuario_por_email(
        postgis_session, "usuario.inativo@sintetico.cope.gov.br"
    )
    r_inativo = await api_client.get("/api/v1/auth/me", headers={"X-Dev-User-Id": str(inativo.id)})
    assert r_inativo.status_code == 403

    bloqueado = await _obter_usuario_por_email(
        postgis_session, "usuario.bloqueado@sintetico.cope.gov.br"
    )
    r_bloqueado = await api_client.get(
        "/api/v1/auth/me", headers={"X-Dev-User-Id": str(bloqueado.id)}
    )
    assert r_bloqueado.status_code == 403


async def test_dev_users_desativado_em_modo_oidc(api_client: httpx.AsyncClient) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(AUTH_MODE="OIDC")
    try:
        resp = await api_client.get("/api/v1/auth/dev-users")
        assert resp.status_code == 404
    finally:
        app.dependency_overrides.pop(get_settings, None)


async def test_catalogo_cenas_projecoes_anti_oracle_e_bloqueio_admin(
    api_client: httpx.AsyncClient,
    postgis_session: AsyncSession,
) -> None:
    sil = await _obter_usuario_por_email(
        postgis_session, "solicitante.silencioso@sintetico.cope.gov.br"
    )
    desc = await _obter_usuario_por_email(
        postgis_session, "solicitante.descoberta@sintetico.cope.gov.br"
    )
    eng = await _obter_usuario_por_email(
        postgis_session, "engenheiro.cope@sintetico.cope.gov.br"
    )
    admin = await _obter_usuario_por_email(
        postgis_session, "admin.sistema@sintetico.cope.gov.br"
    )

    cena_restrita = (
        await postgis_session.execute(
            select(CenaStac).where(CenaStac.classificacao == ClassificacaoCena.RESTRITA.value)
        )
    ).scalars().first()
    assert cena_restrita is not None

    # SILENCIOSO: não vê nenhuma cena RESTRITA
    r_sil = await api_client.get("/api/v1/cenas", headers={"X-Dev-User-Id": str(sil.id)})
    assert r_sil.status_code == 200
    assert all(item["classificacao"] == "ABERTA" for item in r_sil.json()["itens"])

    # DESCOBERTA_LIBERACAO: vê cena RESTRITA apenas como DESCOBERTA_REGIONAL_05
    r_desc = await api_client.get("/api/v1/cenas", headers={"X-Dev-User-Id": str(desc.id)})
    assert r_desc.status_code == 200
    itens_restritos = [i for i in r_desc.json()["itens"] if i["classificacao"] == "RESTRITA"]
    assert itens_restritos
    for item in itens_restritos:
        assert item["tipo_projecao"] == "DESCOBERTA_REGIONAL_05"
        assert "bbox" not in item
        assert "file_checksum_sha256" not in item

    # Anti-oracle espacial: canto da célula de 0,5° fora do bbox real ainda encontra a cena restrita
    min_lon_05, min_lat_05 = cena_restrita.bbox_grade_05[0], cena_restrita.bbox_grade_05[1]
    bbox_canto = f"{min_lon_05 + 0.01},{min_lat_05 + 0.01},{min_lon_05 + 0.02},{min_lat_05 + 0.02}"
    r_oracle = await api_client.get(
        f"/api/v1/cenas?bbox={bbox_canto}&classificacao=RESTRITA",
        headers={"X-Dev-User-Id": str(desc.id)},
    )
    assert r_oracle.status_code == 200
    ids_retornados = {item["id"] for item in r_oracle.json()["itens"]}
    assert str(cena_restrita.id) in ids_retornados

    # ENGENHEIRO_COPE: acesso completo autorizado
    r_eng = await api_client.post(
        f"/api/v1/cenas/{cena_restrita.id}/autorizar-conteudo",
        headers={"X-Dev-User-Id": str(eng.id)},
        json={"operacao": "DOWNLOAD_COG"},
    )
    assert r_eng.status_code == 200
    assert r_eng.json()["autorizado"] is True

    # ADMIN: bloqueado (403) + AlertaSeguranca gerado
    r_admin = await api_client.post(
        f"/api/v1/cenas/{cena_restrita.id}/autorizar-conteudo",
        headers={"X-Dev-User-Id": str(admin.id)},
        json={"operacao": "DOWNLOAD_COG"},
    )
    assert r_admin.status_code == 403
    alertas = (
        await postgis_session.execute(
            select(AlertaSeguranca).where(
                AlertaSeguranca.categoria_etir == "VIOLACAO_SEGREGACAO_FUNCOES_ADMIN"
            )
        )
    ).scalars().all()
    assert len(alertas) >= 1
