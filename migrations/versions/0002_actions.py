"""Approvals, saved steps and trace context"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _active_session_index(statuses: str) -> None:
    op.drop_index("uq_runs_active_session", table_name="runs")
    op.create_index(
        "uq_runs_active_session",
        "runs",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text(f"status IN ({statuses})"),
    )


def upgrade() -> None:
    # Existing rows get the defaults. The application always sends its own values.
    op.add_column(
        "runs",
        sa.Column("messages", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column("runs", sa.Column("crashes", sa.Integer(), nullable=False, server_default="0"))
    op.alter_column("runs", "messages", server_default=None)
    op.alter_column("runs", "crashes", server_default=None)
    op.add_column("runs", sa.Column("traceparent", sa.String(), nullable=True))
    _active_session_index("'queued', 'running', 'waiting'")
    op.create_table(
        "actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("tool", sa.String(), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "step"),
    )


def downgrade() -> None:
    op.drop_table("actions")
    op.execute("UPDATE runs SET status = 'cancelled' WHERE status = 'waiting'")
    _active_session_index("'queued', 'running'")
    op.drop_column("runs", "traceparent")
    op.drop_column("runs", "crashes")
    op.drop_column("runs", "messages")
