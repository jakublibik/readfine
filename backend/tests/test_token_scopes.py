"""API token scopes: REST refuses an MCP token without recording its use, MCP
token types are only issued to those the admin switch lets use MCP, and the
access rule itself."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.auth.dependencies import _auth_by_bearer
from app.auth.scopes import (
    TOKEN_TYPES, is_mcp_type, mcp_allowed_for, token_type_of,
)
from app.rate_limit import limiter
from tests.conftest import make_mock_db, make_scalar_result


# ── REST with an MCP token ────────────────────────────────────────────────────

def _db_with(api_token):
    user = SimpleNamespace(id=1, role="user", settings=None)
    db = make_mock_db()
    db.execute.side_effect = [make_scalar_result(api_token), make_scalar_result(user)]
    return db


@pytest.mark.parametrize("scopes", [["mcp:read"], ["mcp:read", "mcp:write"]])
async def test_rest_refuses_an_mcp_token_and_records_nothing(scopes):
    token = MagicMock(user_id=1, last_used_at=None, scopes=scopes)
    db = _db_with(token)
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="rf_not_a_jwt")
    with pytest.raises(HTTPException) as exc:
        await _auth_by_bearer(creds, db)
    assert exc.value.status_code == 403
    # A refused request must not count as use: that is activity and wakes a paused account.
    assert token.last_used_at is None
    db.commit.assert_not_awaited()


async def test_rest_accepts_an_api_token():
    token = MagicMock(user_id=1, last_used_at=None, scopes=["api"])
    db = _db_with(token)
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="rf_not_a_jwt")
    assert await _auth_by_bearer(creds, db) is not None
    assert token.last_used_at is not None


# ── The access rule ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("access,role,allowed", [
    ("off", "admin", False), ("off", "user", False),
    ("admins", "admin", True), ("admins", "user", False),
    ("all", "admin", True), ("all", "user", True),
    ("nonsense", "admin", False),
])
def test_mcp_allowed_for(access, role, allowed):
    assert mcp_allowed_for(access, role) is allowed


def test_token_types_round_trip_and_only_api_reaches_rest():
    for name, scopes in TOKEN_TYPES.items():
        assert token_type_of(list(scopes)) == name
        assert token_type_of(list(reversed(scopes))) == name
    assert not is_mcp_type("api")
    assert is_mcp_type("mcp_read") and is_mcp_type("mcp_write")
    # mcp:write alone is no type: write without read is never issued.
    assert token_type_of(["mcp:write"]) is None
    # The route refuses an unknown type before it asks this.
    assert not is_mcp_type("bogus")


# ── Issuing tokens ────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reset_rate_limit():
    limiter.reset()
    yield
    limiter.reset()


def _settings(mcp_access):
    return SimpleNamespace(id=1, mcp_access=mcp_access)


def _db_for_create(mock_db, mcp_access):
    """Every query on the create path is either the app settings or the token list."""
    def execute(stmt, *a, **kw):
        if "app_settings" in str(stmt):
            return make_scalar_result(_settings(mcp_access))
        return make_scalar_result([])
    mock_db.execute.side_effect = execute


def _added_tokens(mock_db):
    return [c.args[0] for c in mock_db.add.call_args_list]


@pytest.mark.parametrize("mcp_access", ["off", "admins"])
@pytest.mark.parametrize("token_type", ["mcp_read", "mcp_write"])
def test_user_cannot_post_an_mcp_token_when_the_switch_says_no(
        client, mock_db, mcp_access, token_type):
    _db_for_create(mock_db, mcp_access)
    r = client.post("/settings/tokens", data={"name": "x", "token_type": token_type})
    assert r.status_code == 200
    assert "MCP is not available" in r.text
    assert _added_tokens(mock_db) == []
    mock_db.commit.assert_not_awaited()


def test_admin_can_create_an_mcp_token_in_admins_mode(admin_client, mock_db):
    _db_for_create(mock_db, "admins")
    r = admin_client.post("/settings/tokens", data={"name": "x", "token_type": "mcp_write"})
    assert r.status_code == 200
    (token,) = _added_tokens(mock_db)
    assert token.scopes == ["mcp:read", "mcp:write"]


def test_unknown_type_is_refused(admin_client, mock_db):
    _db_for_create(mock_db, "all")
    r = admin_client.post("/settings/tokens", data={"name": "x", "token_type": "api,mcp:write"})
    assert "Unknown token type" in r.text
    assert _added_tokens(mock_db) == []


def test_plain_api_token_needs_no_switch(client, mock_db):
    _db_for_create(mock_db, "off")
    r = client.post("/settings/tokens", data={"name": "x"})
    assert r.status_code == 200
    (token,) = _added_tokens(mock_db)
    assert token.scopes == ["api"]
