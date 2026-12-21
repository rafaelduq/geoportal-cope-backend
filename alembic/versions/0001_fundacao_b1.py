"""Fundação Etapa B1: PostGIS, tabelas base, índices GIST/GIN e trigger append-only.

Revision ID: 0001_fundacao_b1
Revises:
Create Date: 2026-12-21 15:45:00
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_fundacao_b1"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")

    op.create_table(
        "usuarios",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("nome", sa.String(length=255), nullable=False),
        sa.Column("organizacao", sa.String(length=255), nullable=False),
        sa.Column("perfil", sa.String(length=32), nullable=False),
        sa.Column("status_conta", sa.String(length=32), nullable=False, server_default="ATIVA"),
        sa.Column(
            "escopo_descoberta_restrita",
            sa.String(length=32),
            nullable=False,
            server_default="SILENCIOSO",
        ),
        sa.Column(
            "cenas_restritas_autorizadas_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            nullable=False,
            server_default="{}",
        ),
        sa.Column("oidc_subject", sa.String(length=255), nullable=True),
        sa.Column("ultimo_acesso_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "atualizado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "perfil IN ('SOLICITANTE', 'ENGENHEIRO_COPE', 'ADMIN')",
            name=op.f("ck_usuarios_perfil_valido"),
        ),
        sa.CheckConstraint(
            "status_conta IN ('ATIVA', 'INATIVA', 'BLOQUEADA')",
            name=op.f("ck_usuarios_status_conta_valido"),
        ),
        sa.CheckConstraint(
            "escopo_descoberta_restrita IN ('SILENCIOSO', 'DESCOBERTA_LIBERACAO')",
            name=op.f("ck_usuarios_escopo_descoberta_valido"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usuarios")),
        sa.UniqueConstraint("email", name=op.f("uq_usuarios_email")),
        sa.UniqueConstraint("oidc_subject", name=op.f("uq_usuarios_oidc_subject")),
    )
    op.create_index(op.f("ix_usuarios_email"), "usuarios", ["email"], unique=True)
    op.create_index(op.f("ix_usuarios_perfil"), "usuarios", ["perfil"], unique=False)
    op.create_index(op.f("ix_usuarios_status_conta"), "usuarios", ["status_conta"], unique=False)
    op.create_index(
        "ix_usuarios_cenas_restritas_autorizadas_gin",
        "usuarios",
        ["cenas_restritas_autorizadas_ids"],
        unique=False,
        postgresql_using="gin",
    )

    op.create_table(
        "sistemas_espaciais",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("codigo", sa.String(length=64), nullable=False),
        sa.Column("nome", sa.String(length=150), nullable=False),
        sa.Column("tipo_sensor", sa.String(length=50), nullable=False),
        sa.Column("operador", sa.String(length=150), nullable=False),
        sa.Column(
            "polarizacoes_bandas_suportadas",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("resolucao_espacial_m", sa.Numeric(precision=6, scale=2), nullable=False),
        sa.Column("suporta_nova_coleta", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("conector_chave", sa.String(length=64), nullable=False, server_default="mock"),
        sa.Column(
            "parametros_conector",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("ativo", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "atualizado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sistemas_espaciais")),
        sa.UniqueConstraint("codigo", name=op.f("uq_sistemas_espaciais_codigo")),
    )
    op.create_index(op.f("ix_sistemas_espaciais_codigo"), "sistemas_espaciais", ["codigo"], unique=True)
    op.create_index(op.f("ix_sistemas_espaciais_tipo_sensor"), "sistemas_espaciais", ["tipo_sensor"], unique=False)
    op.create_index(op.f("ix_sistemas_espaciais_ativo"), "sistemas_espaciais", ["ativo"], unique=False)

    op.create_table(
        "cenas_stac",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stac_id", sa.String(length=128), nullable=False),
        sa.Column("sistema_espacial_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("data_aquisicao", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "geometria",
            geoalchemy2.types.Geometry(
                geometry_type="POLYGON",
                srid=4326,
                spatial_index=True,
                from_text="ST_GeomFromEWKT",
                name="geometry",
            ),
            nullable=False,
        ),
        sa.Column("bbox", postgresql.ARRAY(sa.Float()), nullable=False),
        sa.Column(
            "envelope_grade_05",
            geoalchemy2.types.Geometry(
                geometry_type="POLYGON",
                srid=4326,
                spatial_index=True,
                from_text="ST_GeomFromEWKT",
                name="geometry",
            ),
            nullable=False,
        ),
        sa.Column("bbox_grade_05", postgresql.ARRAY(sa.Float()), nullable=False),
        sa.Column("classificacao", sa.String(length=16), nullable=False),
        sa.Column("origem_restricao", sa.String(length=255), nullable=True),
        sa.Column("cog_bucket", sa.String(length=100), nullable=False),
        sa.Column("cog_key", sa.String(length=512), nullable=False),
        sa.Column("thumbnail_key", sa.String(length=512), nullable=True),
        sa.Column("file_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "polarizacoes_disponiveis",
            postgresql.ARRAY(sa.String(length=16)),
            nullable=False,
            server_default="{}",
        ),
        sa.Column("tamanho_estimado_mb", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column(
            "metadados_stac",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("referencia_bruta_zona3", sa.String(length=512), nullable=True),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "atualizado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "classificacao IN ('ABERTA', 'RESTRITA')",
            name=op.f("ck_cenas_stac_classificacao_valida"),
        ),
        sa.CheckConstraint(
            "array_length(bbox, 1) = 4",
            name=op.f("ck_cenas_stac_bbox_4_coordenadas"),
        ),
        sa.CheckConstraint(
            "array_length(bbox_grade_05, 1) = 4",
            name=op.f("ck_cenas_stac_bbox_grade_05_4_coordenadas"),
        ),
        sa.CheckConstraint(
            "(classificacao = 'ABERTA' AND origem_restricao IS NULL) OR "
            "(classificacao = 'RESTRITA' AND origem_restricao IS NOT NULL)",
            name=op.f("ck_cenas_stac_origem_restricao_consistente"),
        ),
        sa.CheckConstraint(
            "char_length(file_checksum_sha256) = 64",
            name=op.f("ck_cenas_stac_checksum_sha256_64_chars"),
        ),
        sa.ForeignKeyConstraint(
            ["sistema_espacial_id"],
            ["sistemas_espaciais.id"],
            name=op.f("fk_cenas_stac_sistema_espacial_id_sistemas_espaciais"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cenas_stac")),
        sa.UniqueConstraint("stac_id", name=op.f("uq_cenas_stac_stac_id")),
    )
    op.create_index(op.f("ix_cenas_stac_stac_id"), "cenas_stac", ["stac_id"], unique=True)
    op.create_index(op.f("ix_cenas_stac_sistema_espacial_id"), "cenas_stac", ["sistema_espacial_id"], unique=False)
    op.create_index(op.f("ix_cenas_stac_data_aquisicao"), "cenas_stac", ["data_aquisicao"], unique=False)
    op.create_index(op.f("ix_cenas_stac_classificacao"), "cenas_stac", ["classificacao"], unique=False)

    op.create_table(
        "pedidos_imageamento",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("protocolo", sa.String(length=40), nullable=False),
        sa.Column("solicitante_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("engenheiro_responsavel_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("sistema_espacial_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("cena_stac_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("modalidade", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="SOLICITADO"),
        sa.Column("status_stapi", sa.String(length=32), nullable=False, server_default="received"),
        sa.Column(
            "geometria_aoi",
            geoalchemy2.types.Geometry(
                geometry_type="POLYGON",
                srid=4326,
                spatial_index=True,
                from_text="ST_GeomFromEWKT",
                name="geometry",
            ),
            nullable=True,
        ),
        sa.Column("janela_inicio", sa.DateTime(timezone=True), nullable=True),
        sa.Column("janela_fim", sa.DateTime(timezone=True), nullable=True),
        sa.Column("justificativa", sa.Text(), nullable=False),
        sa.Column(
            "parametros_solicitados",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "possui_cobertura_acervo_oculta",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("ordem_externa_zona3_id", sa.String(length=128), nullable=True),
        sa.Column(
            "historico",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "atualizado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "modalidade IN ('NOVA_COLETA', 'ATENDIMENTO_ACERVO', 'LIBERACAO_ACESSO')",
            name=op.f("ck_pedidos_imageamento_modalidade_valida"),
        ),
        sa.CheckConstraint(
            "status IN ('SOLICITADO', 'TRIAGEM', 'AGUARDANDO_LIBERACAO', "
            "'APROVADO', 'EM_COLETA', 'ENTREGUE', 'REJEITADO')",
            name=op.f("ck_pedidos_imageamento_status_pedido_valido"),
        ),
        sa.ForeignKeyConstraint(
            ["cena_stac_id"],
            ["cenas_stac.id"],
            name=op.f("fk_pedidos_imageamento_cena_stac_id_cenas_stac"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["engenheiro_responsavel_id"],
            ["usuarios.id"],
            name=op.f("fk_pedidos_imageamento_engenheiro_responsavel_id_usuarios"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["sistema_espacial_id"],
            ["sistemas_espaciais.id"],
            name=op.f("fk_pedidos_imageamento_sistema_espacial_id_sistemas_espaciais"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["solicitante_id"],
            ["usuarios.id"],
            name=op.f("fk_pedidos_imageamento_solicitante_id_usuarios"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pedidos_imageamento")),
        sa.UniqueConstraint("protocolo", name=op.f("uq_pedidos_imageamento_protocolo")),
    )
    op.create_index(op.f("ix_pedidos_imageamento_protocolo"), "pedidos_imageamento", ["protocolo"], unique=True)
    op.create_index(op.f("ix_pedidos_imageamento_solicitante_id"), "pedidos_imageamento", ["solicitante_id"], unique=False)
    op.create_index(op.f("ix_pedidos_imageamento_modalidade"), "pedidos_imageamento", ["modalidade"], unique=False)
    op.create_index(op.f("ix_pedidos_imageamento_status"), "pedidos_imageamento", ["status"], unique=False)
    op.create_index(op.f("ix_pedidos_imageamento_status_stapi"), "pedidos_imageamento", ["status_stapi"], unique=False)

    op.create_table(
        "logs_auditoria",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "ocorrido_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("correlation_id", sa.String(length=64), nullable=False),
        sa.Column("usuario_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("perfil_snapshot", sa.String(length=32), nullable=False),
        sa.Column("status_conta_snapshot", sa.String(length=32), nullable=False),
        sa.Column("ip_origem", sa.String(length=64), nullable=False, server_default="desconhecido"),
        sa.Column("user_agent", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("acao", sa.String(length=100), nullable=False),
        sa.Column("recurso_tipo", sa.String(length=64), nullable=False),
        sa.Column("recurso_id", sa.String(length=128), nullable=True),
        sa.Column("classificacao_recurso", sa.String(length=32), nullable=True),
        sa.Column("decisao", sa.String(length=16), nullable=False),
        sa.Column("motivo_codigo", sa.String(length=100), nullable=True),
        sa.Column(
            "detalhes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("hash_evento_sha256", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "decisao IN ('PERMITIDO', 'NEGADO')",
            name=op.f("ck_logs_auditoria_decisao_valida"),
        ),
        sa.CheckConstraint(
            "char_length(hash_evento_sha256) = 64",
            name=op.f("ck_logs_auditoria_hash_evento_64_chars"),
        ),
        sa.ForeignKeyConstraint(
            ["usuario_id"],
            ["usuarios.id"],
            name=op.f("fk_logs_auditoria_usuario_id_usuarios"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_logs_auditoria")),
    )
    op.create_index(op.f("ix_logs_auditoria_ocorrido_em"), "logs_auditoria", ["ocorrido_em"], unique=False)
    op.create_index(op.f("ix_logs_auditoria_correlation_id"), "logs_auditoria", ["correlation_id"], unique=False)
    op.create_index(op.f("ix_logs_auditoria_usuario_id"), "logs_auditoria", ["usuario_id"], unique=False)
    op.create_index(op.f("ix_logs_auditoria_acao"), "logs_auditoria", ["acao"], unique=False)
    op.create_index(op.f("ix_logs_auditoria_recurso_id"), "logs_auditoria", ["recurso_id"], unique=False)

    op.create_table(
        "alertas_seguranca",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("codigo_incidente", sa.String(length=50), nullable=False),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("severidade", sa.String(length=16), nullable=False),
        sa.Column("categoria_etir", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ABERTO"),
        sa.Column("usuario_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ip_origem", sa.String(length=64), nullable=True),
        sa.Column("resumo_ptbr", sa.Text(), nullable=False),
        sa.Column(
            "logs_relacionados_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "evidencias",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint(
            "severidade IN ('BAIXA', 'MEDIA', 'ALTA', 'CRITICA')",
            name=op.f("ck_alertas_seguranca_severidade_valida"),
        ),
        sa.CheckConstraint(
            "status IN ('ABERTO', 'EM_ANALISE', 'EXPORTADO_ETIR', 'ENCERRADO')",
            name=op.f("ck_alertas_seguranca_status_alerta_valido"),
        ),
        sa.ForeignKeyConstraint(
            ["usuario_id"],
            ["usuarios.id"],
            name=op.f("fk_alertas_seguranca_usuario_id_usuarios"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alertas_seguranca")),
        sa.UniqueConstraint("codigo_incidente", name=op.f("uq_alertas_seguranca_codigo_incidente")),
    )
    op.create_index(op.f("ix_alertas_seguranca_codigo_incidente"), "alertas_seguranca", ["codigo_incidente"], unique=True)
    op.create_index(op.f("ix_alertas_seguranca_criado_em"), "alertas_seguranca", ["criado_em"], unique=False)
    op.create_index(op.f("ix_alertas_seguranca_severidade"), "alertas_seguranca", ["severidade"], unique=False)
    op.create_index(op.f("ix_alertas_seguranca_categoria_etir"), "alertas_seguranca", ["categoria_etir"], unique=False)
    op.create_index(op.f("ix_alertas_seguranca_status"), "alertas_seguranca", ["status"], unique=False)
    op.create_index(op.f("ix_alertas_seguranca_usuario_id"), "alertas_seguranca", ["usuario_id"], unique=False)

    # Garantia física no banco de imutabilidade (append-only) para logs_auditoria.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION bloquear_mutacao_logs_auditoria()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'Violação de integridade: logs_auditoria é estritamente append-only';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_logs_auditoria_append_only
        BEFORE UPDATE OR DELETE ON logs_auditoria
        FOR EACH ROW
        EXECUTE FUNCTION bloquear_mutacao_logs_auditoria();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_logs_auditoria_append_only ON logs_auditoria")
    op.execute("DROP FUNCTION IF EXISTS bloquear_mutacao_logs_auditoria()")

    op.drop_table("alertas_seguranca")
    op.drop_table("logs_auditoria")
    op.drop_table("pedidos_imageamento")
    op.drop_table("cenas_stac")
    op.drop_table("sistemas_espaciais")
    op.drop_table("usuarios")
