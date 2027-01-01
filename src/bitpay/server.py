"""The MCP server over Streamable HTTP. Every tool runs as the user named in the verified bearer token."""
from __future__ import annotations

import inspect
import json
from collections.abc import Callable

import anyio.to_thread
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .agents.team import Team
from .app import App
from .auth import SCOPE, TokenService
from .errors import DomainError, Forbidden
from .identity import Principal
from .journal import jsonable
from .tools import registry
from .tools.knowledge import product_catalog

INSTRUCTIONS = """A simulated payment system. All money and people are synthetic. Identity comes from the login token; an id in an argument gives no permission.
A `prepare` tool moves nothing. Approvals belong to the person and the version they saw. A waiting state is an answer: do not poll in a loop."""
ASSISTANT = "assist_customer"


def _as_result(answer: dict) -> CallToolResult:
    """A business refusal is marked as an error for the protocol, and keeps its code and details."""
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(answer, ensure_ascii=False))], structured_content=answer, is_error=answer.get("status") == "ERROR")


def _caller(app: App) -> Principal:
    token = get_access_token()

    if token is None or token.subject is None:
        raise Forbidden("נדרשת כניסה למערכת")

    return app.principal(token.subject)


def _expose(app: App, name: str, run: Callable[[Principal, dict], dict], signature: inspect.Signature) -> Callable:
    """An async tool with the public arguments only. Blocking work runs in a thread, so one slow call does not stop the others."""
    async def tool(**arguments: object) -> CallToolResult:
        try:
            principal = await anyio.to_thread.run_sync(_caller, app)
            answer = await anyio.to_thread.run_sync(run, principal, arguments)
        except DomainError as refusal:
            answer = {"status": "ERROR", **refusal.as_dict(), "tool": name}

        return _as_result(answer)

    tool.__name__ = name
    tool.__signature__ = signature.replace(return_annotation=CallToolResult)

    return tool


def build(app: App, team: Team, tokens: TokenService) -> MCPServer:
    server = MCPServer("bitpay", instructions=INSTRUCTIONS, version="1.0.0", token_verifier=tokens,
                       auth=AuthSettings(issuer_url=tokens.resource, resource_server_url=tokens.resource, required_scopes=[SCOPE], validate_token_resource=True))

    for name, tool in registry.TOOLS.items():
        def run(principal: Principal, arguments: dict, chosen: str = name) -> dict:
            return registry.call(app, principal, chosen, **arguments)

        server.add_tool(_expose(app, name, run, registry.public_signature(tool)), name=name, description=inspect.getdoc(tool),
                        annotations=ToolAnnotations(read_only_hint=registry.is_read_only(name)))

    def assist_customer(message: str, request_id: str | None = None) -> dict:
        """Ask in free text. Agents may read and draft for the caller; they never approve. Repeat the same request_id when retrying."""

    server.add_tool(_expose(app, ASSISTANT, lambda principal, arguments: jsonable(team.assist(principal, **arguments)), inspect.signature(assist_customer, eval_str=True)),
                    name=ASSISTANT, description=inspect.getdoc(assist_customer))

    @server.resource("catalog://products", name="product_catalog", description="Valid products, plans and deposit products. Read-only.", mime_type="application/json")
    async def catalog() -> str:
        return json.dumps(jsonable(await anyio.to_thread.run_sync(product_catalog, app)), ensure_ascii=False)

    @server.custom_route("/login", methods=["POST"])
    async def login(request: Request) -> Response:
        try:
            body = await request.json()
            user_id, password = str(body["user_id"]).strip().upper(), str(body["password"])
            token = await anyio.to_thread.run_sync(tokens.login, user_id, password)
            principal = await anyio.to_thread.run_sync(app.principal, user_id)
            response = JSONResponse({"token": token, "user_id": user_id, "role": principal.role})
        except DomainError as refusal:
            response = JSONResponse({"message": refusal.message}, status_code=401)
        except (ValueError, KeyError, TypeError):
            response = JSONResponse({"message": "נדרשים user_id ו־password"}, status_code=400)

        return response

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return server
