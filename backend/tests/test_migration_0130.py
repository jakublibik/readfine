"""Migration 0130's downgrade revokes every live token without the api scope.

The code before 0130 knows no scopes and would take a read-only MCP token for a
full API token. Runs against the real (dev) DB in a rolled-back transaction and
skips if unreachable.
"""
import importlib.util
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings as app_settings

_PATH = Path(__file__).parent.parent / "alembic" / "versions" / "0130_api_token_scopes_and_mcp_access.py"
_spec = importlib.util.spec_from_file_location("m0130", _PATH)
m0130 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m0130)


@pytest_asyncio.fixture
async def pg():
    engine = create_async_engine(app_settings.database_url)
    try:
        conn = await engine.connect()
    except Exception as exc:
        await engine.dispose()
        from tests.conftest import db_unreachable
        db_unreachable(exc)
    trans = await conn.begin()
    try:
        yield conn
    finally:
        await trans.rollback()
        await conn.close()
        await engine.dispose()


async def test_downgrade_revokes_tokens_without_api(pg):
    conn = pg
    u = uuid.uuid4().hex[:12]
    user_id = (await conn.execute(text(
        "INSERT INTO users (email, password_hash, display_name, role, is_active) "
        "VALUES (:e, 'x', 'mig', 'user', true) RETURNING id"), {"e": f"m0130-{u}@ex.invalid"})).scalar_one()
    rows = {
        "api": ["api"],
        "mcp_read": ["mcp:read"],
        "mcp_write": ["mcp:read", "mcp:write"],
    }
    ids = {}
    for name, scopes in rows.items():
        ids[name] = (await conn.execute(text(
            "INSERT INTO api_tokens (user_id, name, token_hash, token_prefix, scopes) "
            "VALUES (:u, :n, :h, 'p', :s) RETURNING id"),
            {"u": user_id, "n": name, "h": f"{u}-{name}", "s": scopes})).scalar_one()

    await conn.run_sync(_downgrade_on)

    revoked = dict((await conn.execute(text(
        "SELECT id, revoked_at IS NOT NULL FROM api_tokens WHERE user_id = :u"),
        {"u": user_id})).all())
    assert revoked == {ids["api"]: False, ids["mcp_read"]: True, ids["mcp_write"]: True}


def _downgrade_on(sync_conn):
    # Only the revoke runs: dropping the columns would take the evidence with them,
    # and the rollback undoes the UPDATE anyway.
    with patch.object(m0130.op, "get_bind", return_value=sync_conn), \
            patch.object(m0130.op, "execute", side_effect=lambda sql: sync_conn.exec_driver_sql(sql)), \
            patch.object(m0130.op, "drop_constraint"), patch.object(m0130.op, "drop_column"):
        m0130.downgrade()
