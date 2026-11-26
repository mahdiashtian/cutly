"""Record restore completion in the same transaction as replacement."""

import sqlalchemy as sa
from alembic import op

revision = "0004_applied_restores"
down_revision = "0003_broadcast_recipients"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("applied_restores", sa.Column("id", sa.String(64), primary_key=True))


def downgrade() -> None:
    op.drop_table("applied_restores")
