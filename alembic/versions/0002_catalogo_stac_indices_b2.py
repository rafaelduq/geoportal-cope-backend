"""Índices GIN e composto para busca multifacetada STAC (Etapa B2).

Revision ID: 0002_catalogo_stac_indices_b2
Revises: 0001_fundacao_b1
Create Date: 2026-12-21 16:25:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_catalogo_stac_indices_b2"
down_revision: str | None = "0001_fundacao_b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_cenas_stac_polarizacoes_gin",
        "cenas_stac",
        ["polarizacoes_disponiveis"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_cenas_stac_metadados_gin",
        "cenas_stac",
        ["metadados_stac"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_cenas_stac_classificacao_data",
        "cenas_stac",
        ["classificacao", "data_aquisicao"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_cenas_stac_classificacao_data", table_name="cenas_stac")
    op.drop_index("ix_cenas_stac_metadados_gin", table_name="cenas_stac")
    op.drop_index("ix_cenas_stac_polarizacoes_gin", table_name="cenas_stac")
