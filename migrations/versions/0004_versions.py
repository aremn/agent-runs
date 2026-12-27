"""Pin a run to an immutable agent version."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "versions",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("instructions", sa.String(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.execute("""
        CREATE FUNCTION reject_version_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Agent versions cannot be updated';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_version BEFORE UPDATE ON versions
        FOR EACH ROW EXECUTE FUNCTION reject_version_update()
    """)
    op.add_column("runs", sa.Column("version", sa.String(), sa.ForeignKey("versions.name")))


def downgrade() -> None:
    op.drop_column("runs", "version")
    op.drop_table("versions")
    op.execute("DROP FUNCTION reject_version_update()")
