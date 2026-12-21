"""Adiciona campos de triagem, prioridade, AOI bbox e índices para Fila COPE (Etapa B3).

Revision ID: 0003_pedidos_fila_cope_b3
Revises: 0002_catalogo_stac_indices_b2
Create Date: 2026-12-21 18:15:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_pedidos_fila_cope_b3"
down_revision: str | None = "0002_catalogo_stac_indices_b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "pedidos_imageamento",
        sa.Column(
            "prioridade",
            sa.String(length=16),
            nullable=False,
            server_default="MEDIA",
        ),
    )
    op.add_column(
        "pedidos_imageamento",
        sa.Column("finalidade", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "pedidos_imageamento",
        sa.Column(
            "orgao_demandante",
            sa.String(length=255),
            nullable=False,
            server_default="Não informado",
        ),
    )
    op.add_column(
        "pedidos_imageamento",
        sa.Column("bbox_aoi", postgresql.ARRAY(sa.Float()), nullable=True),
    )
    op.add_column(
        "pedidos_imageamento",
        sa.Column("motivo_rejeicao", sa.Text(), nullable=True),
    )

    op.execute(
        """
        UPDATE pedidos_imageamento AS p
        SET orgao_demandante = u.organizacao
        FROM usuarios AS u
        WHERE p.solicitante_id = u.id
          AND p.orgao_demandante = 'Não informado';
        """
    )
    op.execute(
        """
        UPDATE pedidos_imageamento
        SET motivo_rejeicao = justificativa
        WHERE status = 'REJEITADO'
          AND motivo_rejeicao IS NULL;
        """
    )

    op.create_check_constraint(
        op.f("ck_pedidos_imageamento_prioridade_pedido_valida"),
        "pedidos_imageamento",
        "prioridade IN ('BAIXA', 'MEDIA', 'ALTA', 'CRITICA')",
    )
    op.create_check_constraint(
        op.f("ck_pedidos_imageamento_bbox_aoi_4_coordenadas"),
        "pedidos_imageamento",
        "bbox_aoi IS NULL OR array_length(bbox_aoi, 1) = 4",
    )

    op.create_index(
        op.f("ix_pedidos_imageamento_prioridade"),
        "pedidos_imageamento",
        ["prioridade"],
        unique=False,
    )
    op.create_index(
        "ix_pedidos_imageamento_fila_cope",
        "pedidos_imageamento",
        ["status", "prioridade", "criado_em"],
        unique=False,
    )
    op.create_index(
        "ix_pedidos_imageamento_concorrencia",
        "pedidos_imageamento",
        ["sistema_espacial_id", "status", "janela_inicio", "janela_fim"],
        unique=False,
    )
    op.create_index(
        "ix_pedidos_imageamento_cobertura_oculta",
        "pedidos_imageamento",
        ["possui_cobertura_acervo_oculta", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_pedidos_imageamento_engenheiro_responsavel_id"),
        "pedidos_imageamento",
        ["engenheiro_responsavel_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_pedidos_imageamento_cena_stac_id"),
        "pedidos_imageamento",
        ["cena_stac_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_pedidos_imageamento_cena_stac_id"), table_name="pedidos_imageamento")
    op.drop_index(op.f("ix_pedidos_imageamento_engenheiro_responsavel_id"), table_name="pedidos_imageamento")
    op.drop_index("ix_pedidos_imageamento_cobertura_oculta", table_name="pedidos_imageamento")
    op.drop_index("ix_pedidos_imageamento_concorrencia", table_name="pedidos_imageamento")
    op.drop_index("ix_pedidos_imageamento_fila_cope", table_name="pedidos_imageamento")
    op.drop_index(op.f("ix_pedidos_imageamento_prioridade"), table_name="pedidos_imageamento")

    op.drop_constraint(
        op.f("ck_pedidos_imageamento_bbox_aoi_4_coordenadas"),
        "pedidos_imageamento",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_pedidos_imageamento_prioridade_pedido_valida"),
        "pedidos_imageamento",
        type_="check",
    )

    op.drop_column("pedidos_imageamento", "motivo_rejeicao")
    op.drop_column("pedidos_imageamento", "bbox_aoi")
    op.drop_column("pedidos_imageamento", "orgao_demandante")
    op.drop_column("pedidos_imageamento", "finalidade")
    op.drop_column("pedidos_imageamento", "prioridade")
