"""Journal recipient outcomes before advancing campaign progress."""

import sqlalchemy as sa
from alembic import op

revision = "0003_broadcast_recipients"
down_revision = "0002_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "broadcast_recipients",
        sa.Column("broadcast_id", sa.Integer(), sa.ForeignKey("broadcasts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), primary_key=True),
        sa.Column("error", sa.Text()),
        sa.Column("skipped", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("broadcast_recipients")
