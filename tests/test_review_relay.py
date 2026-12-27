import hashlib
import json
import runpy
import secrets
import select
import socket
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest

RELAY = Path(__file__).resolve().parents[1] / "deploy/send-review/relay.py"
API = "/ya-ma/approve/api"
ORIGIN = "https://ya-ma-approve.grebennikov.xyz"
IDENT = "abcdef01" * 4
REPLY = secrets.token_urlsafe(32)
DROP = secrets.token_urlsafe(32)
PUT = {
    "op": "put",
    "id": IDENT,
    "box": secrets.token_urlsafe(75),
    "reply_hash": hashlib.sha256(REPLY.encode("ascii")).hexdigest(),
    "drop_hash": hashlib.sha256(DROP.encode("ascii")).hexdigest(),
}
ANSWER = {"op": "reply", "id": IDENT, "secret": REPLY, "box": secrets.token_urlsafe(60)}
GET = {"op": "get", "id": IDENT}
POLL = {"op": "poll", "id": IDENT, "secret": DROP}
DELETE = {**POLL, "op": "drop"}


@contextmanager
def relay(**options):
    assert RELAY.is_file(), "Missing standalone deployment entry point"
    make_server = runpy.run_path(str(RELAY))["make_server"]
    with make_server(("127.0.0.1", 0), **options) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def request(data, method="POST", path=API, **headers):
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            headers.setdefault("Content-Type", "application/json")
            conn = HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                assert "no-store" in response.headers["Cache-Control"]
                assert "Access-Control-Allow-Origin" not in response.headers
                assert "Set-Cookie" not in response.headers
                assert response.headers.get_content_type() == "application/json"
                return response.status, json.load(response)
            finally:
                conn.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


def test_reply_and_drop_capabilities_are_independent_and_not_disclosed(capsys):
    with relay() as request:
        assert request(PUT)[0] == 200
        assert request(GET, Origin=ORIGIN) == (200, {"box": PUT["box"]})
        assert request(POLL) == (200, {"box": None})
        for operation, wrong in [(ANSWER, DROP), (POLL, REPLY), (DELETE, REPLY)]:
            assert request({**operation, "secret": wrong}) == (403, {"ok": False})
        assert request(ANSWER)[0] == 200
        assert request(POLL) == (200, {"box": ANSWER["box"]})
        assert request(DELETE)[0] == 200
        for operation in (GET, ANSWER, POLL, DELETE):
            assert request(operation) == (404, {"ok": False})
    assert capsys.readouterr() == ("", "")


def test_identical_retries_cannot_replace_or_extend_a_review():
    now = 1000.0
    with relay(clock=lambda: now) as request:
        assert request(PUT)[0] == 200
        now += 599
        assert request(PUT)[0] == 200
        assert request({**PUT, "box": ANSWER["box"]})[0] == 409
        assert request({**PUT, "reply_hash": "0" * 64})[0] == 409
        assert request({**PUT, "drop_hash": "1" * 64})[0] == 409
        assert request(ANSWER)[0] == 200
        assert request(ANSWER)[0] == 200
        assert request({**ANSWER, "box": PUT["box"]})[0] == 409
        assert request(PUT)[0] == 200
        assert request(GET) == (200, {"box": PUT["box"]})
        assert request(POLL) == (200, {"box": ANSWER["box"]})
        now += 1
        for operation in (GET, ANSWER, POLL, DELETE):
            assert request(operation)[0] == 404


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"path": "/api"}, 404),
        ({"path": API + "?private-url"}, 404),
        ({"method": "GET"}, 405),
        ({"method": "OPTIONS"}, 405),
        ({"Origin": "null"}, 403),
        ({"Origin": "https://plugins.grebennikov.xyz"}, 403),
        ({"Origin": "http://ya-ma-approve.grebennikov.xyz"}, 403),
        ({"Origin": ORIGIN + ".invalid"}, 403),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Type": "application/jsonp"}, 415),
        ({"Transfer-Encoding": "chunked"}, 400),
        ({"Content-Length": "5000000"}, 413),
    ],
)
def test_http_rejection_does_not_write_or_log_inputs(headers, status, capsys):
    with relay() as request:
        # Header-only errors can reject the request before accepting its body.
        body = (
            b""
            if {"method", "Transfer-Encoding", "Content-Length"} & headers.keys()
            else PUT
        )
        assert request(body, **headers) == (status, {"ok": False})
        assert request(GET)[0] == 404
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "invalid",
    [
        b"{",
        b"\xff",
        b"[]",
        b"[" * 1500 + b"]" * 1500,
        b'{"op":"reply","op":"get","id":"' + IDENT.encode() + b'"}',
        {},
        {**PUT, "id": IDENT.upper()},
        {**PUT, "id": IDENT[:-1]},
        {**PUT, "op": "new"},
        {**PUT, "op": ["put"]},
        {**PUT, "subject": "private"},
        {**PUT, "reply_hash": PUT["drop_hash"]},
        {**PUT, "drop_hash": "G" * 64},
        {**PUT, "reply_hash": "a" * 63},
        {**PUT, "box": None},
        {**PUT, "box": ""},
        {**PUT, "box": "abc="},
        {**PUT, "box": "A"},
        {**PUT, "box": "AB"},
        {**PUT, "box": "+zzz"},
        {**PUT, "box": "a" * (4 * 1024 * 1024 + 4)},
        {**ANSWER, "box": "a" * 4100},
        {**GET, "secret": DROP},
        {**POLL, "secret": DROP + "="},
        {**DELETE, "secret": "!" * 43},
        {**ANSWER, "secret": "a" * 43},
        {**ANSWER, "secret": REPLY[:-1]},
    ],
)
def test_rejects_malformed_envelopes_before_lookup(invalid):
    with relay() as request:
        assert request(invalid) == (400, {"ok": False})
        assert request(GET)[0] == 404


def test_maximum_request_and_response_are_accepted():
    with relay() as request:
        box = "a" * (4 * 1024 * 1024)
        assert (
            request(
                {**PUT, "box": box},
                **{"Content-Type": "application/json; charset=utf-8"},
            )[0]
            == 200
        )
        assert request(GET) == (200, {"box": box})
        assert request({**ANSWER, "box": "b" * 4096})[0] == 200
        assert request(POLL) == (200, {"box": "b" * 4096})


def test_full_store_reserves_room_for_answers_and_recovers_on_drop_and_expiry():
    now = 0
    another = {**PUT, "id": "2" * 32}
    with relay(clock=lambda: now, max_items=1) as request:
        assert request(PUT)[0] == 200
        assert request(another)[0] == 503
        assert request(PUT)[0] == 200
        assert request(ANSWER)[0] == 200
        assert request(POLL) == (200, {"box": ANSWER["box"]})
        assert request(DELETE)[0] == 200
        assert request(another)[0] == 200
        now += 600
        assert request(PUT)[0] == 200


def test_byte_limit_is_separate_from_count_limit():
    with relay(max_bytes=len(PUT["box"])) as request:
        assert request(PUT)[0] == 200
        assert request({**PUT, "id": "1" * 32})[0] == 503
        assert request(GET) == (200, {"box": PUT["box"]})
        assert request(DELETE)[0] == 200
        assert request({**PUT, "id": "1" * 32})[0] == 200


def test_rate_limit_applies_to_invalid_requests_without_persisting_peers():
    now = 5.0
    with relay(clock=lambda: now, rate=2) as request:
        assert request(GET)[0] == 404
        assert request(PUT, Origin="null")[0] == 403
        assert request(PUT)[0] == 429
        now += 1.0
        assert request(GET)[0] == 404
        assert request(PUT)[0] == 200


def test_rate_limit_handles_separate_header_and_body_packets():
    make_server = runpy.run_path(str(RELAY))["make_server"]
    with make_server(("127.0.0.1", 0), clock=lambda: 10, rate=1) as server:
        assert server.admit()
        thread = Thread(target=server.handle_request, daemon=True)
        thread.start()
        conn = HTTPConnection(*server.server_address, timeout=3)
        try:
            body = json.dumps(PUT).encode()
            conn.putrequest("POST", API)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            # An early close with pending body bytes can turn 429 into a TCP reset.
            assert not select.select([conn.sock], [], [], 0.2)[0]
            conn.send(body)
            assert conn.getresponse().status == 429
            assert not server.reviews
        finally:
            conn.close()
            thread.join(3)


def test_isolated_relay_serves_requests_without_reverse_dns(monkeypatch):
    def offline(address):
        pytest.fail(f"Unexpected reverse lookup for {address}")

    monkeypatch.setattr(socket, "gethostbyaddr", offline)
    with relay() as request:
        assert request(GET) == (404, {"ok": False})


def test_standalone_process_serves_local_api_without_dependencies_or_logs(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    command = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(RELAY),
        "--bind",
        host,
        "--port",
        str(port),
    ]
    with subprocess.Popen(
        command, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as proc:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    pytest.fail(
                        f"relay exited with {proc.returncode}: {proc.stderr.read(2048)!r}"
                    )
                conn = HTTPConnection(host, port, timeout=2)
                try:
                    conn.connect()
                    break
                except (ConnectionRefusedError, TimeoutError):
                    conn.close()
                    time.sleep(0.05)
            else:
                pytest.fail("relay did not start listening within 8 seconds")
            # Only retry the connection. Retrying a slow response queues
            # extra requests on the single-threaded relay.
            with closing(conn):
                conn.sock.settimeout(5)
                conn.request(
                    "POST", API, json.dumps(GET), {"Content-Type": "application/json"}
                )
                response = conn.getresponse()
                assert response.status == 404
                assert json.load(response) == {"ok": False}
        finally:
            if proc.poll() is None:
                proc.terminate()
            stdout, stderr = proc.communicate(timeout=5)
    assert stdout == stderr == b""
    assert not list(tmp_path.iterdir())


def test_catalog_cannot_read_answer_or_discard_a_cli_request():
    with relay() as request:
        assert request(PUT)[0] == 200
        for operation in (GET, ANSWER, POLL, DELETE):
            assert (
                request(operation, Origin="https://plugins.grebennikov.xyz")[0] == 403
            )
        assert request(POLL) == (200, {"box": None})
        assert request(ANSWER, Origin=ORIGIN)[0] == 200
        assert request(POLL) == (200, {"box": ANSWER["box"]})
        assert request(DELETE)[0] == 200
