"""agent_deployments: encrypted SSH credentials for one-click web console

Revision ID: i0j1k2l3m4n5
Revises: h9i0j1k2l3m4
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "i0j1k2l3m4n5"
down_revision: Union[str, None] = "h9i0j1k2l3m4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_deployments", sa.Column("ssh_secret_enc", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_deployments", "ssh_secret_enc")
