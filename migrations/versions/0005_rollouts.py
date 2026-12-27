"""Rollouts of new agent versions, and the verdicts on their answers"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rollouts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("stable", sa.String(), sa.ForeignKey("versions.name"), nullable=True),
        sa.Column("candidate", sa.String(), sa.ForeignKey("versions.name"), nullable=False),
        sa.Column("share", sa.Float(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_rollouts_running",
        "rollouts",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.add_column(
        "runs", sa.Column("rollout_id", sa.Integer(), sa.ForeignKey("rollouts.id"), nullable=True)
    )
    op.create_index("ix_runs_rollout_id", "runs", ["rollout_id"])
    op.create_table(
        "verdicts",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=False, unique=True),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("failure", sa.String(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("verdicts")
    op.drop_index("ix_runs_rollout_id", "runs")
    op.drop_column("runs", "rollout_id")
    op.drop_table("rollouts")
