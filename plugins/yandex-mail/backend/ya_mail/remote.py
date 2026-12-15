"""Single-owner Streamable HTTP behind a local HTTPS reverse proxy."""

import os
import re
import secrets
from functools import wraps
from urllib.parse import urlsplit
from uuid import UUID

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import Response

from . import server
from .accounts import Problem, address


def rule_server(account, rule_id):
    """Expose only status, execution and acknowledgement for one configured rule."""
    email = address(account).lower()
    try:
        target = str(UUID(rule_id))
    except (ValueError, TypeError):
        raise Problem("Укажите UUID сохранённого правила.") from None
    restricted = FastMCP("Ya-Ma routing")

    def bind(tool):
        @wraps(tool)
        def run(**kwargs):
            if (
                kwargs["account"].lower() != email
                or kwargs.get("rule_id") != target
                or kwargs.get("skip_missing_uids")
                or any(item.skip_calendar for item in kwargs.get("decisions") or [])
            ):
                raise Problem(
                    "Операция вне разрешений правила. Обратитесь к владельцу."
                )
            return tool(**kwargs)

        return run

    restricted.add_tool(bind(server.routing_rule_status), annotations=server.READ)
    for tool in (server.run_routing_rule, server.acknowledge_routing_rule):
        restricted.add_tool(bind(tool), annotations=server.NONDESTRUCTIVE_WRITE)
    return restricted


def application(public_origin, token, mcp=server.mcp):
    if not token or not re.fullmatch(r"[A-Za-z0-9_\-]{43,256}", token):
        raise Problem(
            "Задайте в окружении службы случайный ключ из 43–256 символов base64url."
        )
    url = urlsplit(public_origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
    ):
        raise Problem("Укажите HTTPS-адрес своего шлюза без пути, логина и параметров.")
    origin = f"https://{url.netloc}"
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[url.netloc],
        allowed_origins=[origin],
    )
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    app = mcp.streamable_http_app()
    expected = f"Bearer {token}".encode("ascii")

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            values = Headers(scope=scope).getlist("authorization")
            if len(values) != 1 or not secrets.compare_digest(
                values[0].encode("latin-1"), expected
            ):
                response = Response(
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
                )
                return await response(scope, receive, send)
        await app(scope, receive, send)

    return authenticated


def serve(public_origin, port, *, rule_account=None, rule_id=None):
    if (rule_account is None) != (rule_id is None):
        raise Problem("Для ограниченного шлюза укажите и --rule-account, и --rule-id.")
    scoped = rule_id is not None
    selected = rule_server(rule_account, rule_id) if scoped else server.mcp
    key = "YA_MAIL_RULE_TOKEN" if scoped else "YA_MAIL_MCP_TOKEN"
    token = os.environ.get(key)
    if scoped and (not token or token == os.environ.get("YA_MAIL_MCP_TOKEN")):
        raise Problem("Задайте отдельный YA_MAIL_RULE_TOKEN для исполнителя правила.")
    app = application(public_origin, token, selected)
    if not scoped:
        from .cli import start_background

        start_background()
    uvicorn.run(app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False)
