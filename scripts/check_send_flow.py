"""Mobile approval through the real relay and worker. SMTP and IMAP are in-memory."""

import asyncio
import io
import json
import runpy
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from mcp.shared.memory import create_connected_server_and_client_session
from playwright.sync_api import sync_playwright
from ya_mail import accounts, delivery, outbox, server
from ya_mail import approval_phone as phone

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "deploy" / "send-review"
sys.path.insert(0, str(ROOT / "tests"))
from conftest import Box, Vault
from test_cleanup_memory import roles


def exercise(browser, relay):
    browser_page = browser.new_page(viewport={"width": 375, "height": 812})

    def route(request):
        url = request.request.url
        file = url.removeprefix(phone.FORM)
        if url.startswith(phone.FORM) and file in ("", "app.js", "style.css"):
            request.fulfill(path=ASSETS / (file or "index.html"))
        elif url == phone.FORM + "api":
            origin = request.request.header_value("origin")
            assert origin == "https://" + phone.HOST
            conn = HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            conn.request(
                "POST",
                phone.PATH + "api",
                request.request.post_data_buffer,
                {"Origin": origin, "Content-Type": "application/json"},
            )
            result = conn.getresponse()
            request.fulfill(
                status=result.status,
                body=result.read(),
                content_type="application/json",
            )
            conn.close()
        else:
            request.abort()

    browser_page.route("**/*", route)
    private = io.StringIO()
    connected = Event()

    def pair():
        phone.pair()
        connected.set()

    with patch.object(phone, "_terminal", return_value=private):
        pairing = Thread(target=pair, daemon=True)
        pairing.start()
        for _ in range(100):
            if "#pair." in private.getvalue():
                break
            time.sleep(0.05)
        assert "#pair." in private.getvalue()
        browser_page.goto(private.getvalue().strip().splitlines()[-1])
        browser_page.get_by_role("button", name="Привязать устройство").click(
            timeout=5000
        )
        browser_page.get_by_text("Ключ сохранён").wait_for(timeout=5000)
        assert connected.wait(8)
    email = "test@example.org"
    accounts.save(accounts.Account(email, "send", "fixture"))
    box = Box()
    roles(box)
    sent = []

    def accept(message, **kwargs):
        sent.append((time.monotonic(), kwargs))
        box.data["Sent"][1] = message.as_bytes()
        return {}

    worker = []

    def spawn(job):
        thread = Thread(target=delivery.run, args=(job,), daemon=True)
        worker.append(thread)
        thread.start()

    key = str(uuid4())

    async def request():
        args = {
            "account": email,
            "request_id": key,
            "letter": {
                "to": ["new@example.org"],
                "subject": "Печать",
                "text": "Проверка перед печатью",
                "attachments": [{"name": "макет.pdf", "content_base64": "YWJj"}],
            },
        }
        async with create_connected_server_and_client_session(server.mcp) as session:
            response = await session.call_tool("send_email", args)
            assert not response.isError
            assert (
                await session.call_tool("send_email", args)
            ).content == response.content
            return json.loads(response.content[0].text)

    watching = Event()

    async def follow():
        async with create_connected_server_and_client_session(server.mcp) as session:
            states = []
            for step in range(5):
                result = await session.call_tool(
                    "list_outbox",
                    {
                        "account": email,
                        "request_id": key,
                        "wait_seconds": 40 if step else 0,
                    },
                )
                assert not result.isError
                current = json.loads(result.content[0].text)
                assert current["request_id"] == key
                states.append(current["status"])
                if not step:
                    assert current["status"] == "awaiting_confirmation"
                    watching.set()
                if current["status"] not in ("queued", "awaiting_confirmation"):
                    assert "queued" in states
                    return current
        raise AssertionError("No terminal status received")

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch.object(delivery, "mailbox", lambda _: nullcontext(box)),
        patch.object(server, "mailbox", lambda _: nullcontext(box)),
        patch.object(
            outbox,
            "outgoing",
            lambda _: nullcontext(SimpleNamespace(send_message=accept)),
        ),
        patch.object(delivery, "spawn", spawn),
    ):
        pending = pool.submit(asyncio.run, request()).result()
        assert pending["status"] == "awaiting_confirmation" and not sent
        browser_page.goto(pending["confirmation_url"])
        browser_page.get_by_text("Проверка перед печатью").wait_for(timeout=5000)
        assert not sent
        report = pool.submit(asyncio.run, follow())
        assert watching.wait(10)
        start = time.monotonic()
        browser_page.get_by_role("button", name="Отправить").click(timeout=5000)
        browser_page.get_by_text("Согласие передано").wait_for(timeout=5000)
        for thread in worker:
            thread.join(50)
            assert not thread.is_alive()
        assert len(sent) == 1 and sent[0][0] - start >= 30
        assert sent[0][1] == {"from_addr": email, "to_addrs": ["new@example.org"]}
        final = report.result(timeout=10)
        assert final == server.list_outbox(email, request_id=key)[0]
        assert final["status"] == "sent" and final["sent_copy"] == "saved"
        assert pending["message_id"] == final["result"]["message_id"]
        assert not relay.reviews
        assert pool.submit(asyncio.run, request()).result() == final and len(sent) == 1
        print(
            "MCP + encrypted phone + HTTP relay + worker: 1 SMTP call, Sent verified, no duplicates"
        )


def main():
    make_server = runpy.run_path(str(ASSETS / "relay.py"))["make_server"]
    with (
        make_server(("127.0.0.1", 0)) as relay,
        tempfile.TemporaryDirectory() as tmp,
        patch.object(accounts, "DATA", Path(tmp)),
        patch.object(accounts, "vault", return_value=Vault()),
        patch.object(
            phone,
            "HTTPSConnection",
            lambda host, timeout: HTTPConnection(
                "127.0.0.1", relay.server_port, timeout=timeout
            ),
        ),
        sync_playwright() as play,
    ):
        Thread(target=relay.serve_forever, daemon=True).start()
        browser = play.chromium.launch()
        try:
            exercise(browser, relay)
        finally:
            browser.close()
            relay.shutdown()


if __name__ == "__main__":
    main()
