"""Probe modern MCP requests and the legacy handshake without a live mailbox.

Run with the project's Python. Exit zero after measurement, even if modern
requests are rejected. Exit nonzero if a control fails or the probe breaks.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager, nullcontext
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

TARGET = "2026-07-28"
CLIENT = {"name": "ya-ma-probe", "version": "1"}
SCRIPT = Path(__file__).resolve()
PROBE_ERRORS = (
    OSError,
    EOFError,
    KeyError,
    IndexError,
    ValueError,
    TypeError,
    RuntimeError,
    ExceptionGroup,
)


def protocol_version(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError
    return value


def modern_request(method):
    # https://modelcontextprotocol.io/specification/2026-07-28/schema#requestmetaobject
    meta = {
        "io.modelcontextprotocol/protocolVersion": TARGET,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": CLIENT,
    }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta}}


def summarize(reply):
    if "error" in reply:
        return {"error_code": int(reply["error"]["code"])}
    result = reply["result"]
    if "tools" in result:
        return {"ok": True, "tools": len(result["tools"])}
    supported = [protocol_version(v) for v in result["supportedVersions"]]
    return {"ok": True, "supportedVersions": supported}


def isolate(directory):
    # Windows Known Folder APIs can ignore LOCALAPPDATA. Override DATA directly.
    os.environ["LOCALAPPDATA"] = directory
    sys.path.insert(0, str(SCRIPT.parents[1] / "plugins/yandex-mail/backend"))
    from ya_mail import accounts

    accounts.DATA = Path(directory) / "profile"
    logging.disable(logging.CRITICAL)


@asynccontextmanager
async def stdio():
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(SCRIPT),
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4 * 1024 * 1024,
    )

    async def post(message, headers):
        child.stdin.write(json.dumps(message).encode() + b"\n")
        await child.stdin.drain()
        if "id" in message:
            while line := await child.stdout.readline():
                reply = json.loads(line)
                if "result" in reply or "error" in reply:
                    return reply, None
            raise EOFError

    try:
        yield post
    finally:
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), 2)
        except TimeoutError:
            child.kill()
            await child.wait()


@asynccontextmanager
async def http():
    import httpx
    from ya_mail import remote

    token = secrets.token_urlsafe(32)
    origin = "https://probe.invalid"
    app = remote.application(origin, token)
    async with (
        remote.server.mcp.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=origin,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        ) as client,
    ):

        async def post(message, headers):
            response = await client.post("/mcp", json=message, headers=headers)
            return response.json() if response.content else {}, response.status_code

        yield post


async def legacy(post):
    async def request(i, method, params, headers):
        reply, _ = await post(
            {"jsonrpc": "2.0", "id": i, "method": method, "params": params}, headers
        )
        if "error" in reply:
            raise RuntimeError(int(reply["error"]["code"]))
        if reply["id"] != i:
            raise ValueError
        return reply["result"]

    init = await request(
        1,
        "initialize",
        {
            "protocolVersion": TARGET,
            "capabilities": {},
            "clientInfo": CLIENT,
        },
        {},
    )
    selected = protocol_version(init["protocolVersion"])
    headers = {"MCP-Protocol-Version": selected}
    notification = await post(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers
    )
    if notification is not None and notification[1] != 202:
        raise ValueError
    tools = await request(2, "tools/list", {}, headers)
    result = await request(
        3,
        "tools/call",
        {
            "name": "list_accounts",
            "arguments": {},
        },
        headers,
    )
    if (
        result.get("isError")
        or json.loads(result["content"][0]["text"])["accounts"] != []
    ):
        raise ValueError
    return {"protocolVersion": selected, "tools": len(tools["tools"]), "accounts": 0}


async def check(transport):
    report = {}
    for method in ("server/discover", "tools/list"):
        try:
            async with transport() as post, asyncio.timeout(15):
                reply, status = await post(
                    modern_request(method),
                    {
                        "MCP-Protocol-Version": TARGET,
                        "Mcp-Method": method,
                    },
                )
                report[method] = summarize(reply)
                if status:
                    report[method]["http_status"] = status
        except PROBE_ERRORS as exc:
            report[method] = {"failure": type(exc).__name__}
    try:
        async with transport() as post, asyncio.timeout(20):
            report["legacy"] = await legacy(post)
    except PROBE_ERRORS as exc:
        report["legacy"] = {"failure": type(exc).__name__}
        if isinstance(exc, RuntimeError) and exc.args and type(exc.args[0]) is int:
            report["legacy"]["error_code"] = exc.args[0]
    return report


async def run():
    report = {"requested": TARGET, "mcp_sdk": version("mcp")}
    report["stdio"] = await check(stdio)
    # The gateway is stateless, but the ASGI lifespan runs once.
    try:
        async with http() as post:
            report["http"] = await check(lambda: nullcontext(post))
    except PROBE_ERRORS as exc:
        report["http"] = {"startup": {"failure": type(exc).__name__}}
    print(json.dumps(report, indent=2))
    return int(
        any(
            "failure" in step
            for key in ("stdio", "http")
            for step in report[key].values()
        )
    )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        isolate(directory)
        if sys.argv[1:] == ["--stdio"]:
            from ya_mail.server import mcp

            mcp.run()
        else:
            sys.exit(asyncio.run(run()))
