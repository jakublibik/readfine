"""The MCP server and the ASGI endpoint that sits in front of it.

Spike (step 0 of the MCP plan): one tool, `whoami`, behind provisional auth. The
real wrapper (access switch, Origin check, scopes, rate limit) comes in step 2.
"""
from contextvars import ContextVar
from dataclasses import dataclass

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import select
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

import app.database as db
from app.auth.security import hash_token
from app.models.auth import ApiToken
from app.models.user import User


@dataclass(frozen=True)
class McpPrincipal:
    user_id: int
    email: str
    display_name: str
    role: str


# Set by the endpoint for the duration of one request, read by the tools. The user
# always comes from the token, never from a tool argument.
current_principal: ContextVar[McpPrincipal | None] = ContextVar(
    "mcp_current_principal", default=None)


def _principal() -> McpPrincipal:
    principal = current_principal.get()
    if principal is None:  # the endpoint never calls the SDK without one
        raise RuntimeError("MCP tool called without an authenticated principal")
    return principal


class WhoAmI(BaseModel):
    user_id: int
    email: str
    display_name: str
    role: str


def build_server() -> MCPServer:
    server = MCPServer(name="Readfine")

    @server.tool(description="Return the Readfine account this MCP connection acts as.")
    def whoami() -> WhoAmI:
        # A model, not a dict: the SDK then publishes an output schema and returns
        # structuredContent alongside the text.
        p = _principal()
        return WhoAmI(user_id=p.user_id, email=p.email,
                      display_name=p.display_name, role=p.role)

    return server


class McpEndpoint:
    """ASGI endpoint for POST /mcp: authenticates, then hands the request to the SDK.

    Answers errors itself as JSON instead of raising HTTPException: the app's
    handler would turn a 401 outside /api/ into a redirect to /login.
    """

    def __init__(self, server: MCPServer):
        # stateless + JSON: no session state to keep in one process, no SSE streams.
        # The SDK's own Host/Origin protection only lets localhost through; Host is
        # checked by TrustedHostMiddleware (and Origin by this wrapper, from step 2).
        self._sdk_app = server.streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] != "POST":
            # A GET would open a server-sent event stream that never ends.
            await JSONResponse({"error": "Method not allowed"}, status_code=405,
                               headers={"Allow": "POST"})(scope, receive, send)
            return

        principal = await self._authenticate(scope)
        if principal is None:
            await JSONResponse({"error": "Not authenticated"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return

        token = current_principal.set(principal)
        try:
            await self._sdk_app(scope, receive, send)
        finally:
            current_principal.reset(token)

    async def _authenticate(self, scope: Scope) -> McpPrincipal | None:
        # Provisional (spike): any live API token. Scopes and the usage write come in
        # steps 1 and 2.
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, credential = auth.partition(" ")
        if scheme.lower() != "bearer" or not credential:
            return None
        async with db.async_session_factory() as session:
            row = (await session.execute(
                select(User)
                .join(ApiToken, ApiToken.user_id == User.id)
                .where(ApiToken.token_hash == hash_token(credential.strip()),
                       ApiToken.revoked_at.is_(None),
                       User.is_active.is_(True))
            )).scalar_one_or_none()
            if row is None:
                return None
            return McpPrincipal(row.id, row.email, row.display_name, row.role)
