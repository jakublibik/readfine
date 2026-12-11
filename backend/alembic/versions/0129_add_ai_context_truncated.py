"""flag AI contexts that hit the model's output-token cap

The counterpart of ai_summary_truncated (0086) for the on-demand context, which
until now threw the signal away. Existing rows are false: there is no telling
after the fact which of them were cut off.

Adding a column with a constant default does not rewrite the table.

Revision ID: 0129
Revises: 0128
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op

revision = "0129"
down_revision = "0128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_article_states",
        sa.Column("ai_context_truncated", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
    )
    op.alter_column("user_article_states", "ai_context_truncated", server_default=None)


def downgrade() -> None:
    op.drop_column("user_article_states", "ai_context_truncated")
