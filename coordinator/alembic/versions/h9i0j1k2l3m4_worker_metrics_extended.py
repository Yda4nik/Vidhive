"""worker_metrics: disk totals, disk IO rates, uptime, error/retry counters

Revision ID: h9i0j1k2l3m4
Revises: g7b8c9d0e1f2
Create Date: 2026-11-22
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "h9i0j1k2l3m4"
down_revision: Union[str, None] = "g7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("worker_metrics", sa.Column("disk_total_gb", sa.Float(), nullable=True))
    op.add_column("worker_metrics", sa.Column("disk_read_bps", sa.Float(), nullable=True))
    op.add_column("worker_metrics", sa.Column("disk_write_bps", sa.Float(), nullable=True))
    op.add_column("worker_metrics", sa.Column("uptime_s", sa.Integer(), nullable=True))
    op.add_column("worker_metrics", sa.Column("errors_total", sa.Integer(), nullable=True))
    op.add_column("worker_metrics", sa.Column("retries_total", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("worker_metrics", "retries_total")
    op.drop_column("worker_metrics", "errors_total")
    op.drop_column("worker_metrics", "uptime_s")
    op.drop_column("worker_metrics", "disk_write_bps")
    op.drop_column("worker_metrics", "disk_read_bps")
    op.drop_column("worker_metrics", "disk_total_gb")
