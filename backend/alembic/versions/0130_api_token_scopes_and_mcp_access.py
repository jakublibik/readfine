"""API token scopes and the MCP access switch

Every token so far is a REST token, so existing rows get {api}. An MCP token gets
mcp:read (and mcp:write for one that may also mark articles read).

app_settings.mcp_access decides who may use /mcp: off (the default), admins, or all.
Switching it off leaves MCP tokens in place; they just stop working.

The downgrade revokes every live token without the api scope first. The code before
this migration knows no scopes and would take a read-only MCP token for a full API
token.

Revision ID: 0130
Revises: 0129
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0130"
down_revision = "0129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "api_tokens",
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{api}'")),
    )
    op.create_check_constraint(
        "ck_api_tokens_scopes", "api_tokens",
        "cardinality(scopes) > 0 AND scopes <@ ARRAY['api', 'mcp:read', 'mcp:write']::text[]",
    )
    op.add_column(
        "app_settings",
        sa.Column("mcp_access", sa.String(10), nullable=False, server_default="off"),
    )
    op.create_check_constraint(
        "ck_app_settings_mcp_access", "app_settings",
        "mcp_access IN ('off', 'admins', 'all')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE api_tokens SET revoked_at = now() "
        "WHERE revoked_at IS NULL AND NOT ('api' = ANY(scopes))"
    )
    op.drop_constraint("ck_app_settings_mcp_access", "app_settings", type_="check")
    op.drop_column("app_settings", "mcp_access")
    op.drop_constraint("ck_api_tokens_scopes", "api_tokens", type_="check")
    op.drop_column("api_tokens", "scopes")
