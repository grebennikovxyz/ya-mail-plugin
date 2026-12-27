"""Run the shipped nginx rules and real relay on private, temporary loopback ports."""

import json
import runpy
import secrets
import socket
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

ASSETS = Path(__file__).resolve().parents[1] / "deploy/send-review"
HOST = "ya-ma-approve.grebennikov.xyz"
BASE = "/ya-ma/approve/"
CATALOG = "plugins.grebennikov.xyz"


def check(port):
    def request(path, expected, method="GET", host=HOST, origin=None):
        headers = {"Host": host, "Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        body = None
        if method == "POST":
            body = json.dumps({"op": "get", "id": secrets.token_hex(16)})
        conn = HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            conn.request(method, path, body, headers)
            res = conn.getresponse()
            data = res.read()
            assert res.status == expected, (path, host, origin, res.status)
            for name in ("Set-Cookie", "Access-Control-Allow-Origin", "Location"):
                assert name not in res.headers
            assert res.headers["Cache-Control"] == "no-store"
            assert res.headers["Referrer-Policy"] == "no-referrer"
            policy = res.headers["Content-Security-Policy"]
            assert "connect-src 'self'" in policy and "frame-ancestors 'none'" in policy
            return data
        finally:
            conn.close()

    for name in ("", "index.html", "app.js", "style.css"):
        assert (
            request(BASE + name, 200) == (ASSETS / (name or "index.html")).read_bytes()
        )
        assert not request(BASE + name, 200, "HEAD")
    for path in (
        "/",
        "/ya-ma/connect/",
        "/statistics/visit",
        BASE + "relay.py",
        BASE + "?q=1",
    ):
        request(path, 404)
    request(BASE, 404, host=CATALOG)
    request(BASE, 405, "POST")
    api = BASE + "api"
    request(api, 405)
    request(api, 405, "OPTIONS")
    request(api, 404, "POST", host=CATALOG)
    for origin in (None, "https://" + HOST):
        assert json.loads(request(api, 404, "POST", origin=origin)) == {"ok": False}
    for origin in ("null", "https://" + CATALOG, "https://example.org"):
        assert json.loads(request(api, 403, "POST", origin=origin)) == {"ok": False}


def main():
    nginx = sys.argv[1] if len(sys.argv) > 1 else "nginx"
    make_server = runpy.run_path(str(ASSETS / "relay.py"))["make_server"]
    with TemporaryDirectory() as tmp, make_server(("127.0.0.1", 0)) as relay:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        rules = (ASSETS / "send-review.nginx").read_text()
        if (
            rules.count("listen ") != 1
            or "listen 80;" not in rules
            or "ya-ma-relay:8788" not in rules
        ):
            raise RuntimeError(
                "Unexpected deployment template, refusing to launch nginx"
            )
        rules = rules.replace("listen 80;", f"listen 127.0.0.1:{port};")
        rules = rules.replace("ya-ma-relay:8788", f"127.0.0.1:{relay.server_port}")
        root = f"/usr/share/nginx/html/{HOST}/send-review/current/"
        rules = rules.replace(root, f'"{ASSETS}/"')
        conf = Path(tmp) / "nginx.conf"
        conf.write_text(
            "daemon off; master_process off; pid nginx.pid; error_log stderr crit;\n"
            "events {}\nhttp { access_log off; client_body_temp_path body; "
            "proxy_temp_path proxy; fastcgi_temp_path fastcgi; uwsgi_temp_path uwsgi; "
            "scgi_temp_path scgi;\n"
            + (ASSETS / "limits.nginx").read_text()
            + rules
            + "}\n"
        )
        args = [nginx, "-e", "stderr", "-p", tmp + "/", "-c", str(conf)]
        subprocess.run(args + ["-t"], check=True)
        Thread(target=relay.serve_forever, daemon=True).start()
        with subprocess.Popen(args) as process:
            try:
                for _ in range(100):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=1):
                            break
                    except ConnectionRefusedError:
                        if process.poll() is not None:
                            raise
                        time.sleep(0.03)
                check(port)
                print(
                    "nginx and relay OK: dedicated host, static files, restrictions and Origin"
                )
            finally:
                process.terminate()
                relay.shutdown()


if __name__ == "__main__":
    main()
