"""Motor de Entregas Otimizadas (jobs_entrega) e índices de governança/auditoria (Etapa B4).

Revision ID: 0004_entregas_admin_b4
Revises: 0003_pedidos_fila_cope_b3
Create Date: 2026-12-21 21:40:00
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_entregas_admin_b4"
down_revision: str | None = "0003_pedidos_fila_cope_b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "jobs_entrega",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("protocolo_entrega", sa.String(length=48), nullable=False),
        sa.Column("solicitante_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cena_stac_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("pedido_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("perfil_entrega", sa.String(length=40), nullable=False),
        sa.Column("modo_entrega", sa.String(length=32), nullable=False),
        sa.Column(
            "polarizacoes_selecionadas",
            postgresql.ARRAY(sa.String(length=16)),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "geometria_aoi_recorte",
            geoalchemy2.types.Geometry(
                geometry_type="POLYGON",
                srid=4326,
                spatial_index=True,
                from_text="ST_GeomFromEWKT",
                name="geometry",
            ),
            nullable=True,
        ),
        sa.Column("bbox_aoi_recorte", postgresql.ARRAY(sa.Float()), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="ENFILEIRADO"),
        sa.Column("tamanho_original_referencia_mb", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("tamanho_estimado_mb", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("economia_banda_pct", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("staging_bucket", sa.String(length=100), nullable=False),
        sa.Column("staging_key", sa.String(length=512), nullable=True),
        sa.Column("content_type", sa.String(length=100), nullable=False, server_default="image/tiff"),
        sa.Column("tamanho_bytes", sa.BigInteger(), nullable=True),
        sa.Column("expira_em_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sha256_pacote", sa.String(length=64), nullable=True),
        sa.Column("marca_dagua_rastreio_id", sa.String(length=96), nullable=False),
        sa.Column("referencia_bruta_zona3", sa.String(length=512), nullable=True),
        sa.Column("destino_sftp_referencia", sa.String(length=255), nullable=True),
        sa.Column("downloads_realizados", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mensagem_erro", sa.Text(), nullable=True),
        sa.Column(
            "parametros_execucao",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "criado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("concluido_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "atualizado_em",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "perfil_entrega IN ('OPERACIONAL_COG_16BIT', 'TECNICO_COMPLETO_SLC')",
            name=op.f("ck_jobs_entrega_perfil_entrega_valido"),
        ),
        sa.CheckConstraint(
            "modo_entrega IN ('DOWNLOAD_COMPLETO', 'CLIP_AND_SHIP', 'SFTP_ASSINCRONO')",
            name=op.f("ck_jobs_entrega_modo_entrega_valido"),
        ),
        sa.CheckConstraint(
            "status IN ('ENFILEIRADO', 'PROCESSANDO', 'PRONTO', 'EXPIRADO', 'FALHOU')",
            name=op.f("ck_jobs_entrega_status_job_entrega_valido"),
        ),
        sa.CheckConstraint(
            "bbox_aoi_recorte IS NULL OR array_length(bbox_aoi_recorte, 1) = 4",
            name=op.f("ck_jobs_entrega_bbox_aoi_recorte_4_coords"),
        ),
        sa.CheckConstraint(
            "economia_banda_pct >= 0 AND economia_banda_pct <= 100",
            name=op.f("ck_jobs_entrega_economia_banda_pct_faixa"),
        ),
        sa.CheckConstraint(
            "sha256_pacote IS NULL OR char_length(sha256_pacote) = 64",
            name=op.f("ck_jobs_entrega_sha256_pacote_64_chars"),
        ),
        sa.ForeignKeyConstraint(
            ["cena_stac_id"],
            ["cenas_stac.id"],
            name=op.f("fk_jobs_entrega_cena_stac_id_cenas_stac"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["pedido_id"],
            ["pedidos_imageamento.id"],
            name=op.f("fk_jobs_entrega_pedido_id_pedidos_imageamento"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["solicitante_id"],
            ["usuarios.id"],
            name=op.f("fk_jobs_entrega_solicitante_id_usuarios"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs_entrega")),
        sa.UniqueConstraint("protocolo_entrega", name=op.f("uq_jobs_entrega_protocolo_entrega")),
        sa.UniqueConstraint(
            "marca_dagua_rastreio_id",
            name=op.f("uq_jobs_entrega_marca_dagua_rastreio_id"),
        ),
    )

    op.create_index(
        op.f("ix_jobs_entrega_protocolo_entrega"),
        "jobs_entrega",
        ["protocolo_entrega"],
        unique=True,
    )
    op.create_index(
        op.f("ix_jobs_entrega_solicitante_id"),
        "jobs_entrega",
        ["solicitante_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_entrega_cena_stac_id"),
        "jobs_entrega",
        ["cena_stac_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_entrega_pedido_id"),
        "jobs_entrega",
        ["pedido_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_entrega_status"),
        "jobs_entrega",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_entrega_expira_em_utc"),
        "jobs_entrega",
        ["expira_em_utc"],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_entrega_marca_dagua_rastreio_id"),
        "jobs_entrega",
        ["marca_dagua_rastreio_id"],
        unique=True,
    )
    op.create_index(
        "ix_jobs_entrega_pico_usuario",
        "jobs_entrega",
        ["solicitante_id", "criado_em"],
        unique=False,
    )
    op.create_index(
        "ix_jobs_entrega_status_expira",
        "jobs_entrega",
        ["status", "expira_em_utc"],
        unique=False,
    )

    # Índices de higiene de contas e filtros do Console ADMIN / Auditoria
    op.create_index(
        "ix_usuarios_higiene_acesso",
        "usuarios",
        ["status_conta", "perfil", "ultimo_acesso_em"],
        unique=False,
    )
    op.create_index(
        "ix_logs_auditoria_decisao_ocorrido",
        "logs_auditoria",
        ["decisao", "ocorrido_em"],
        unique=False,
    )
    op.create_index(
        "ix_logs_auditoria_recurso_tipo",
        "logs_auditoria",
        ["recurso_tipo"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_logs_auditoria_recurso_tipo", table_name="logs_auditoria")
    op.drop_index("ix_logs_auditoria_decisao_ocorrido", table_name="logs_auditoria")
    op.drop_index("ix_usuarios_higiene_acesso", table_name="usuarios")

    op.drop_index("ix_jobs_entrega_status_expira", table_name="jobs_entrega")
    op.drop_index("ix_jobs_entrega_pico_usuario", table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_marca_dagua_rastreio_id"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_expira_em_utc"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_status"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_pedido_id"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_cena_stac_id"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_solicitante_id"), table_name="jobs_entrega")
    op.drop_index(op.f("ix_jobs_entrega_protocolo_entrega"), table_name="jobs_entrega")
    op.drop_table("jobs_entrega")
