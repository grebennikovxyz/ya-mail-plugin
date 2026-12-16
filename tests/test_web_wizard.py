import http.client
import io
import threading
from http.server import HTTPServer
from urllib.parse import urlencode

from ya_mail import web_wizard


def test_custom_form_only_accepts_private_fields_after_pairing(monkeypatch):
    writes = []
    monkeypatch.setattr(
        web_wizard, "connect", lambda *args, **kw: writes.append((args, kw))
    )
    with HTTPServer(
        ("127.0.0.1", 0), web_wizard.handler("secret", imap=True)
    ) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def request(data=None):
                with_conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=4
                )
                with_conn.request(
                    "POST" if data else "GET",
                    "/",
                    urlencode(data, doseq=True) if data else None,
                    {
                        "Origin": f"http://127.0.0.1:{server.server_port}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                response = with_conn.getresponse()
                html = response.read().decode()
                with_conn.close()
                return response.status, html

            status, html = request()
            assert status == 200 and "Подключить IMAP" in html
            assert 'name="preset" value="yandex" checked' in html
            assert 'value="imap.yandex.ru"' in html
            assert 'value="smtp.yandex.ru"' in html
            assert f'href="{web_wizard.wizard.PASSWORDS}"' in html
            assert 'id="app-password-help"' in html and "«Почта»" in html
            fields = {
                "pair": "wrong",
                "email": "qa@example.org",
                "password": " a! ",
                "mode": "read",
                "host": "mx.example.org",
                "login": "",
                "port": "993",
                "security": "tls",
                "smtp_host": "",
                "smtp_port": "465",
                "smtp_security": "tls",
            }
            status, retry = request(fields)
            assert status == 403 and not writes
            assert 'name="preset" value="yandex" checked' not in retry
            assert " a! " not in retry and "mx.example.org" not in retry
            fields["pair"] = "secret"
            assert request({**fields, "host": ["mx", "other"]})[0] == 400
            assert request({**fields, "preset": "yandex"})[0] == 400
            preset = {k: fields[k] for k in ("pair", "email", "mode", "password")}
            assert request({**preset, "preset": "other"})[0] == 400
            assert (
                request({**preset, "preset": "yandex", "host": "mx.example.org"})[0]
                == 400
            )
            assert not writes
            assert request(fields)[0] == 200
            assert writes[0][0] == ("qa@example.org", " a! ", "read")
            assert writes[0][1]["settings"]["host"] == "mx.example.org"
            assert request(fields)[0] == 410
            server.connected = False
            assert (
                request({**preset, "preset": "yandex", "password": "fixture"})[0] == 200
            )
            assert writes[1] == (("qa@example.org", "fixture", "read"), {})
            server.connected = False
            incoming = {k: v for k, v in fields.items() if not k.startswith("smtp_")}
            assert request({**incoming, "mode": "send"})[0] == 400
            assert request(incoming)[0] == 200
            assert writes[2][1]["settings"]["host"] == "mx.example.org"
        finally:
            server.shutdown()
            thread.join()


def test_denied_form_drains_bounded_body_before_reply():
    setup = web_wizard.handler("fixture")
    request = object.__new__(setup)
    request.path = "/"
    request.server = HTTPServer(("127.0.0.1", 0), setup)
    with request.server:
        request.headers = http.client.HTTPMessage()
        request.headers["Host"] = f"127.0.0.1:{request.server.server_port}"
        request.headers["Origin"] = "https://other.example"
        request.headers["Content-Length"] = "5"
        request.rfile = io.BytesIO(b"bad=1")
        request.page = lambda status, body: (status, request.rfile.tell())
        assert request.do_POST() == (403, 5)


def test_phone_form_requires_pairing_and_same_origin(monkeypatch):
    writes = []
    monkeypatch.setattr(web_wizard, "connect", lambda *args: writes.append(args))
    with HTTPServer(("127.0.0.1", 0), web_wizard.handler("test-pair")) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"

        def call(method, body=None, **headers):
            conn = http.client.HTTPConnection(
                "127.0.0.1", server.server_port, timeout=4
            )
            conn.request(method, "/", body, headers)
            response = conn.getresponse()
            data = response.read().decode()
            conn.close()
            return response, data

        try:
            response, html = call("GET")
            assert response.getheader("Referrer-Policy") == "same-origin"
            assert (
                response.status == 200
                and response.getheader("Cache-Control") == "no-store"
            )
            assert 'type="password"' in html and "https://id.yandex.ru/" in html
            assert call("GET", Host="unrelated.example")[0].status == 404
            fields = {
                "email": "qa@example.org",
                "password": "sample",
                "mode": "read",
                "pair": "wrong",
            }
            headers = {
                "Origin": origin,
                "Content-Type": "application/x-www-form-urlencoded",
            }
            assert call("POST", urlencode(fields), **headers)[0].status == 403
            fields["pair"] = "test-pair"
            assert (
                call(
                    "POST",
                    urlencode(fields),
                    **{**headers, "Origin": "https://other.example"},
                )[0].status
                == 403
            )
            assert not writes
            response, html = call("POST", urlencode(fields), **headers)
            assert response.status == 200 and "sample" not in html
            assert server.connected and writes == [("qa@example.org", "sample", "read")]
        finally:
            server.shutdown()
            thread.join()
