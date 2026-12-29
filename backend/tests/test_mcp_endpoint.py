"""The /mcp endpoint: the admin switch, Origin, method, token and scope checks in
their order, the rate limit, what counts as use, and the tool plumbing (write
scope, internal errors, the principal under concurrency).

Runs the real app and SDK against the dev DB with throwaway users, deleted after
each test, and skips if the DB is unreachable. The instance-wide switch is not
touched: load_mcp_access is patched instead.
"""
import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest
import pytest_asyncio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import app.database as db
from app.auth.security import create_access_token, generate_token, hash_token
from app.config import settings
from app.mcp.context import logged_tool, mcp_session, require_write

HOST = "readfine.app"
URL = f"https://{HOST}/mcp"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"}}}
JSON_HEADERS = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}


@pytest_asyncio.fixture
async def env():
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        from tests.conftest import db_unreachable
        db_unreachable(exc)

    factory = db.create_session_factory(engine)
    tag = uuid.uuid4().hex[:10]
    tokens: dict[str, str] = {}
    ids: dict[str, int] = {}

    async with engine.begin() as conn:
        for who, role in (("user", "user"), ("other", "user"), ("admin", "admin")):
            ids[who] = (await conn.execute(text(
                "INSERT INTO users (email, password_hash, display_name, role, is_active) "
                "VALUES (:e, 'x', :d, :r, true) RETURNING id"),
                {"e": f"mcp-{who}-{tag}@ex.invalid", "d": f"mcp {who}", "r": role})).scalar_one()
        specs = {
            "api": ("user", ["api"], False),
            "read": ("user", ["mcp:read"], False),
            "write": ("user", ["mcp:read", "mcp:write"], False),
            "revoked": ("user", ["mcp:read"], True),
            "other": ("other", ["mcp:read"], False),
            "admin": ("admin", ["mcp:read"], False),
        }
        for name, (who, scopes, revoked) in specs.items():
            raw = generate_token()
            tokens[name] = raw
            ids[f"token_{name}"] = (await conn.execute(text(
                "INSERT INTO api_tokens (user_id, name, token_hash, token_prefix, scopes, revoked_at) "
                "VALUES (:u, :n, :h, 'p', :s, CASE WHEN :rv THEN now() END) RETURNING id"),
                {"u": ids[who], "n": name, "h": hash_token(raw), "s": scopes,
                 "rv": revoked})).scalar_one()

    access = {"value": "all"}
    try:
        with patch.object(settings, "allowed_hosts", [HOST, "localhost"]), \
                patch("app.database.async_session_factory", factory), \
                patch("app.mcp.server.load_mcp_access",
                      new=AsyncMock(side_effect=lambda _s: access["value"])):
            from app.main import create_app
            app = create_app()
            server = app.state.mcp_server
            _add_test_tools(server)
            # The SDK's task group must close in the task that opened it, and
            # pytest-asyncio tears a fixture down in another one; so it gets a task
            # of its own.
            started, stop = asyncio.Event(), asyncio.Event()

            async def run_manager():
                async with server.session_manager.run():
                    started.set()
                    await stop.wait()

            task = asyncio.create_task(run_manager())
            await started.wait()
            try:
                yield _Env(app, tokens, ids, access, engine)
            finally:
                stop.set()
                await task
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE email LIKE :p"),
                               {"p": f"mcp-%-{tag}@ex.invalid"})
        await engine.dispose()


def _add_test_tools(server):
    @server.tool()
    @logged_tool
    async def t_write() -> str:
        require_write()
        return "written"

    @server.tool()
    @logged_tool
    async def t_crash() -> str:
        async with mcp_session() as session:
            await session.execute(text(
                "SELECT secret_column FROM no_such_table WHERE pw = 'p4ssw0rd'"))
        return "unreachable"

    @server.tool()
    @logged_tool
    async def t_slow() -> str:
        async with mcp_session() as session:
            await session.execute(text("SELECT pg_sleep(5)"))
        return "unreachable"


class _Env:
    def __init__(self, app, tokens, ids, access, engine):
        self.app, self.tokens, self.ids, self.access, self.engine = app, tokens, ids, access, engine

    def http(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                 base_url=f"https://{HOST}")

    async def post(self, token=None, body=INIT, headers=None, method="POST"):
        h = dict(JSON_HEADERS)
        if token:
            h["Authorization"] = f"Bearer {token}"
        h.update(headers or {})
        async with self.http() as c:
            return await c.request(method, "/mcp", json=body, headers=h)

    @asynccontextmanager
    async def client(self, token, mode="legacy"):
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app),
                                  headers={"Authorization": f"Bearer {token}"})
        async with Client(streamable_http_client(URL, http_client=http), mode=mode) as c:
            yield c

    async def last_used(self, name):
        async with self.engine.connect() as conn:
            return (await conn.execute(text("SELECT last_used_at FROM api_tokens WHERE id = :i"),
                                       {"i": self.ids[f"token_{name}"]})).scalar_one()


# ── The checks, in order ──────────────────────────────────────────────────────

async def test_switched_off_is_404_and_looks_nothing_up(env):
    env.access["value"] = "off"
    with patch("app.mcp.server.lookup_api_token", new=AsyncMock()) as lookup:
        r = await env.post(env.tokens["read"])
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    lookup.assert_not_awaited()
    assert await env.last_used("read") is None


async def test_foreign_origin_is_refused(env):
    r = await env.post(env.tokens["read"], headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = await env.post(env.tokens["read"], headers={"Origin": "null"})
    assert r.status_code == 403
    r = await env.post(env.tokens["read"], headers={"Origin": f"https://{HOST}"})
    assert r.status_code == 200


async def test_wildcard_host_does_not_admit_every_origin(env):
    with patch.object(settings, "allowed_hosts", ["*"]):
        r = await env.post(env.tokens["read"], headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_only_post(env):
    async with env.http() as c:
        r = await c.get("/mcp", headers={"Authorization": f"Bearer {env.tokens['read']}"})
    assert r.status_code == 405
    assert r.headers["allow"] == "POST"


@pytest.mark.parametrize("credential", [None, "nonsense", "revoked", "jwt"])
async def test_no_valid_api_token_is_401(env, credential):
    if credential == "revoked":
        token = env.tokens["revoked"]
    elif credential == "jwt":
        # A password login's JWT for the same user: MCP takes API tokens only.
        token = create_access_token(env.ids["user"], "user", 0)
    else:
        token = credential
    r = await env.post(token)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    # JSON, not the app's redirect to /login.
    assert r.json() == {"error": "Not authenticated"}


async def test_rest_token_is_403_and_not_recorded(env):
    r = await env.post(env.tokens["api"])
    assert r.status_code == 403
    assert await env.last_used("api") is None


async def test_admins_mode(env):
    env.access["value"] = "admins"
    r = await env.post(env.tokens["read"])
    assert r.status_code == 403
    assert await env.last_used("read") is None
    r = await env.post(env.tokens["admin"])
    assert r.status_code == 200


async def test_off_then_on_brings_the_token_back(env):
    env.access["value"] = "off"
    assert (await env.post(env.tokens["read"])).status_code == 404
    env.access["value"] = "all"
    assert (await env.post(env.tokens["read"])).status_code == 200


async def test_rate_limit_is_per_user(env):
    endpoint = next(r.endpoint for r in env.app.router.routes if getattr(r, "path", "") == "/mcp")
    endpoint.limiter.limit = 2
    endpoint.limiter.reset()
    assert (await env.post(env.tokens["read"])).status_code == 200
    assert (await env.post(env.tokens["read"])).status_code == 200
    # A second token of the same user shares the budget.
    r = await env.post(env.tokens["write"])
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1
    # Another user has their own.
    assert (await env.post(env.tokens["other"])).status_code == 200


async def test_accepted_request_is_recorded_hourly(env):
    assert await env.last_used("read") is None
    assert (await env.post(env.tokens["read"])).status_code == 200
    first = await env.last_used("read")
    assert first is not None
    assert (await env.post(env.tokens["read"])).status_code == 200
    assert await env.last_used("read") == first


async def test_no_request_holds_a_stream_open(env):
    # The 2026-07-28 protocol opens a server-to-client stream by POST, which the check
    # for GET does not see. One held per connected client keeps uvicorn from shutting
    # down, for a reload or a deploy. The SDK serves it unless told not to.
    body = {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen", "params": {
        "notifications": {"toolsListChanged": True},
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {}}}}
    r = await asyncio.wait_for(env.post(env.tokens["read"], body=body, headers={
        "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "subscriptions/listen"}), 5)
    assert r.json()["error"]["code"] == -32601, r.text  # method not found


# ── Through the SDK client ────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_both_protocol_versions_with_the_production_host(env, mode):
    async with env.client(env.tokens["write"], mode=mode) as c:
        res = await c.call_tool("whoami", {})
    assert res.structured_content == {
        "user_id": env.ids["user"], "display_name": "mcp user", "role": "user",
        "can_change_articles": True}


async def test_read_only_token_cannot_call_a_write_tool(env):
    async with env.client(env.tokens["read"]) as c:
        res = await c.call_tool("t_write", {})
    assert res.is_error
    assert "read-only" in res.content[0].text
    async with env.client(env.tokens["write"]) as c:
        res = await c.call_tool("t_write", {})
    assert not res.is_error


async def test_internal_error_hides_the_sql(env, caplog):
    caplog.set_level(logging.DEBUG)
    async with env.client(env.tokens["read"]) as c:
        res = await c.call_tool("t_crash", {})
    assert res.is_error
    assert res.content[0].text.endswith("Internal error")  # the SDK puts the tool name first
    assert "p4ssw0rd" not in caplog.text
    assert "no_such_table" not in caplog.text
    assert "exc=ProgrammingError" in caplog.text


async def test_a_slow_query_is_stopped_and_says_so(env, caplog):
    caplog.set_level(logging.INFO)
    with patch("app.mcp.context.STATEMENT_TIMEOUT_MS", 50):
        async with env.client(env.tokens["read"]) as c:
            res = await c.call_tool("t_slow", {})
    assert res.is_error and "took too long" in res.content[0].text
    assert "outcome=timeout" in caplog.text and "pg_sleep" not in caplog.text
    # The limit went with the transaction: the pooled connection has none.
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SHOW statement_timeout")) == "0"


async def test_concurrent_users_keep_their_own_principal(env):
    async def ask(name, user):
        async with env.client(env.tokens[name]) as c:
            for _ in range(5):
                res = await c.call_tool("whoami", {})
                assert res.structured_content["user_id"] == env.ids[user]
    await asyncio.gather(*(ask(n, u) for n, u in
                           [("read", "user"), ("other", "other"), ("admin", "admin")] * 3))
