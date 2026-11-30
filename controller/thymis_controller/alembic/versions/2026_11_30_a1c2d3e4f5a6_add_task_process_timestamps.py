"""Add started_at/ended_at to task processes.

Revision ID: a1c2d3e4f5a6
Revises: e7c3a9f2b510
Create Date: 2026-11-30 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "a1c2d3e4f5a6"
down_revision = "e7c3a9f2b510"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("task_processes", schema=None) as batch_op:
        batch_op.add_column(sa.Column("started_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("ended_at", sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table("task_processes", schema=None) as batch_op:
        batch_op.drop_column("ended_at")
        batch_op.drop_column("started_at")
