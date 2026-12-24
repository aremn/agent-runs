"""What the agent had read before it asked for an approval"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nobody recorded it for the existing actions, and NULL says so.
    op.add_column("actions", sa.Column("read_before", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("actions", "read_before")
