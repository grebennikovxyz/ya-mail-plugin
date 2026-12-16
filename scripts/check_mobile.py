"""Submit the pairing form in Android Chromium and iOS WebKit emulation."""

import argparse
import re
from http.server import HTTPServer
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from ya_mail import web_wizard


def check_public(docs):
    from http.client import HTTPSConnection
    from urllib.request import urlopen

    from ya_mail import pairing
    from ya_mail.plugin_catalog import catalog

    assert catalog.guide == "https://plugins.grebennikov.xyz/ya-ma/"
    assert pairing.FORM == catalog.guide.rstrip("/")
    assert pairing.DIRECT_FORM == catalog.guide + "connect/"
    connection = HTTPSConnection("plugins.grebennikov.xyz", timeout=15)
    try:
        connection.request("GET", "/ya-ma")
        response = connection.getresponse()
        assert (response.status, response.getheader("Location")) == (
            307,
            "/ya-ma/connect/",
        ), (
            "Check the exact /ya-ma nginx route before releasing",
            response.status,
            response.getheader("Location"),
        )
    finally:
        connection.close()
    with urlopen(catalog.guide, timeout=15) as response:
        assert response.status == 200 and response.geturl() == catalog.guide
        assert b"Ya-Ma" in response.read(200000)
    for name in ("index.html", "setup.js", "setup.css"):
        url = pairing.DIRECT_FORM + ("" if name == "index.html" else name)
        with urlopen(url, timeout=15) as response:
            assert response.status == 200 and response.geturl() == url
            if name == "index.html":
                policy = response.headers.get("Content-Security-Policy", "")
                assert "connect-src 'none'" in policy and "form-action 'none'" in policy
            assert response.read(200000).replace(b"\r\n", b"\n") == (
                docs / name
            ).read_bytes().replace(b"\r\n", b"\n"), name


def sealed_setup(pw, engine, device, public=False, imap=False):
    from functools import partial
    from http.server import SimpleHTTPRequestHandler
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from urllib.parse import urlsplit

    from ya_mail import accounts, pairing, server

    class Entry(SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/ya-ma":
                self.send_response(307)
                self.send_header("Location", "/ya-ma/connect/")
                self.end_headers()
                return
            if self.path.startswith("/ya-ma/connect/"):
                self.path = self.path.removeprefix("/ya-ma/connect")
            super().do_GET()

    docs = Path(__file__).resolve().parents[1] / "docs"
    with (
        TemporaryDirectory() as tmp,
        HTTPServer(("127.0.0.1", 0), partial(Entry, directory=str(docs))) as static,
    ):
        thread = Thread(target=static.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch.object(accounts, "DATA", Path(tmp)),
                patch.object(
                    pairing,
                    "verify",
                    side_effect=lambda email, password, mode, **kw: accounts.Account(
                        email, mode, password
                    ),
                ) as verify,
                patch.object(accounts, "vault"),
            ):
                session = (
                    server.begin_imap_connection()
                    if imap
                    else server.begin_mailbox_connection("qa@example.org")
                )
                url = session["url"]
                fragment = urlsplit(url).fragment
                assert url == pairing.FORM + "#" + fragment
                fallback = pairing.IMAP_FALLBACK if imap else pairing.DIRECT_FORM
                assert session["fallback_url"] == fallback + "#" + fragment
                browser = engine.launch()
                try:
                    page = browser.new_page(**pw.devices[device])
                    target = (
                        url
                        if public
                        else f"http://127.0.0.1:{static.server_port}/ya-ma#{fragment}"
                    )
                    allowed = {
                        target.split("#")[0] + name
                        for name in (
                            "",
                            "/connect/",
                            "/connect/setup.js",
                            "/connect/setup.css",
                        )
                    }
                    resources = []
                    page.on("request", lambda r: resources.append(r.url.split("#")[0]))
                    page.goto(target)
                    assert set(resources) == allowed
                    if imap:
                        expect(
                            page.get_by_role("heading", name="Подключить IMAP")
                        ).to_be_visible(timeout=3500)
                        assert "Яндекс ID" not in page.locator("body").inner_text()
                        assert page.evaluate(
                            "document.documentElement.scrollWidth <= window.innerWidth"
                        )
                        page.on(
                            "request", lambda r: resources.append(r.url.split("#")[0])
                        )
                        before = len(resources)
                        page.locator("#email").fill("qa@example.org")
                        page.locator("#host").fill("imap.example.org")
                        page.locator("#login").fill("operator")
                        page.locator("#security").select_option("starttls")
                        expect(page.locator("#port")).to_have_value("143")
                        expect(page.locator("#smtp_host")).to_be_hidden()
                        page.locator("#mode").select_option("send")
                        page.locator("#smtp_host").fill("smtp.example.org")
                        password = " test! " * 45
                        page.locator("#password").fill(password)
                        page.locator("#encrypt").click()
                        expect(page.locator("#code")).to_have_value(
                            re.compile(r"^YM2\.")
                        )
                        code = page.locator("#code").input_value()
                        assert (
                            "test!" not in code
                            and not page.locator("#password").input_value()
                        )
                        assert len(resources) == before
                        assert server.finish_mailbox_connection(code)["connected"]
                        assert verify.call_args.args == (
                            "qa@example.org",
                            password,
                            "send",
                        )
                        settings = verify.call_args.kwargs["settings"]
                        assert (
                            settings["host"] == "imap.example.org"
                            and settings["login"] == "operator"
                        )
                        assert (
                            settings["smtp_host"] == "smtp.example.org"
                            and settings["security"] == "starttls"
                        )
                        print(f"{device}: private IMAP form OK")
                        return
                    expect(
                        page.get_by_text("Вы подключаете qa@example.org")
                    ).to_be_visible()
                    expect(page.locator("#privacy")).to_be_visible()
                    requests = []
                    page.on("request", lambda request: requests.append(request.url))
                    page.get_by_label("Пароль приложения", exact=True).fill(
                        "fixturepass"
                    )
                    page.get_by_role("button", name="Получить код для чата").click()
                    expect(page.locator("#code")).to_have_value(re.compile(r"^YM1\."))
                    code = page.locator("#code").input_value()
                    assert code.startswith("YM1.") and "fixturepass" not in code
                    assert not requests, "Encrypting a password must not send a request"
                    assert pairing.finish(code)["connected"]
                    verify.assert_called_once_with(
                        "qa@example.org", "fixturepass", "read"
                    )
                    print(
                        f"{device}: {'public' if public else 'local'} encrypted app-password exchange OK"
                    )
                finally:
                    browser.close()
        finally:
            static.shutdown()
            thread.join()


def main():
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--public",
        action="store_true",
        help="Also verify the deployed HTTPS wizard using synthetic credentials",
    )
    public = parser.parse_args().public
    if public:
        check_public(Path(__file__).resolve().parents[1] / "docs")
    with HTTPServer(("127.0.0.1", 0), web_wizard.handler("fixture-code")) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch.object(web_wizard, "connect") as connect,
                sync_playwright() as pw,
            ):
                for engine, device in (
                    (pw.chromium, "Pixel 7"),
                    (pw.webkit, "iPhone 13"),
                ):
                    server.connected = False
                    sealed_setup(pw, engine, device)
                    sealed_setup(pw, engine, device, imap=True)
                    if public:
                        sealed_setup(pw, engine, device, public=True)
                        sealed_setup(pw, engine, device, public=True, imap=True)
                    browser = engine.launch()
                    try:
                        page = browser.new_page(**pw.devices[device], locale="ru-RU")
                        page.goto(f"http://127.0.0.1:{server.server_port}/")
                        assert page.evaluate(
                            "document.documentElement.scrollWidth <= window.innerWidth"
                        )
                        expect(
                            page.get_by_role("link", name="Пароли приложений Яндекс ID")
                        ).to_have_attribute("href", web_wizard.wizard.PASSWORDS)
                        page.get_by_label("Код мастера").fill("fixture-code")
                        page.get_by_label("Полный адрес").fill("qa@example.org")
                        page.get_by_label("Пароль приложения").fill("fixture")
                        page.get_by_role(
                            "button", name="Проверить и подключить"
                        ).click()
                        expect(
                            page.get_by_text("Ящик подключён.", exact=False)
                        ).to_be_visible()
                        connect.assert_called_once_with(
                            "qa@example.org", "fixture", "read"
                        )
                        connect.reset_mock()
                        print(f"{device} ({engine.name}): OK")
                    finally:
                        browser.close()
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
