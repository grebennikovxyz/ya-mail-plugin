"""One in-memory Ya-Ma relay process, behind the buffering HTTPS proxy only."""

import argparse
import hashlib
import hmac
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer

API = "/ya-ma/approve/api"
ORIGIN = "https://ya-ma-approve.grebennikov.xyz"
TTL = 600
MAX_BOX = 4 * 1024 * 1024
MAX_ANSWER = 4096
MAX_BODY = MAX_BOX + 1024
FIELDS = {
    "put": {"op", "id", "box", "reply_hash", "drop_hash"},
    "get": {"op", "id"},
    "reply": {"op", "id", "box", "secret"},
    "poll": {"op", "id", "secret"},
    "drop": {"op", "id", "secret"},
}


def valid_base64url(value):
    # In unpadded base64url the last symbol must have zero unused bits.
    tail = len(value) % 4
    return (
        tail != 1
        and (tail != 2 or value[-1] in "AQgw")
        and (tail != 3 or value[-1] in "AEIMQUYcgkosw048")
        and re.fullmatch("[A-Za-z0-9_-]+", value)
    )


def envelope(pairs):
    data = dict(pairs)
    if len(data) != len(pairs) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError
    op = data.get("op")
    if data.keys() != FIELDS.get(op) or not re.fullmatch("[0-9a-f]{32}", data["id"]):
        raise ValueError
    if op == "put":
        if data["reply_hash"] == data["drop_hash"]:
            raise ValueError
        for key in ("reply_hash", "drop_hash"):
            if not re.fullmatch("[0-9a-f]{64}", data[key]):
                raise ValueError
    if "box" in data:
        limit = MAX_BOX if op == "put" else MAX_ANSWER
        if len(data["box"]) > limit or not valid_base64url(data["box"]):
            raise ValueError
    if "secret" in data and (
        len(data["secret"]) != 43 or not valid_base64url(data["secret"])
    ):
        raise ValueError
    return data


@dataclass(slots=True)
class Review:
    expires: float
    box: str
    reply_hash: str
    drop_hash: str
    answer: str | None = None


class Relay(HTTPServer):
    # A single event loop serializes creation, expiry and the one allowed reply.
    def __init__(
        self,
        address,
        *,
        clock=time.monotonic,
        max_items=256,
        max_bytes=32 * 1024 * 1024,
        rate=60,
    ):
        super().__init__(address, Handler)
        self.clock = clock
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.reviews: dict[str, Review] = {}
        self.recent = deque(maxlen=rate)

    def server_bind(self):
        # HTTPServer resolves the host name before listening. This isolated
        # service only needs the bound address and must start without DNS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def admit(self):
        now = self.clock()
        if len(self.recent) == self.recent.maxlen and self.recent[0] > now - 1:
            return False
        self.recent.append(now)
        return True

    def handle_error(self, request, client_address):
        # socketserver's default traceback includes the peer and request context.
        pass

    def service_actions(self):
        now = self.clock()
        for key, item in list(self.reviews.items()):
            if now >= item.expires:
                del self.reviews[key]

    def exchange(self, data):
        self.service_actions()
        op, key = data["op"], data["id"]
        item = self.reviews.get(key)
        if op == "put":
            fields = data["box"], data["reply_hash"], data["drop_hash"]
            if item is None:
                used = sum(len(review.box) for review in self.reviews.values())
                if (
                    len(self.reviews) >= self.max_items
                    or used + len(data["box"]) > self.max_bytes
                ):
                    return 503, None
                self.reviews[key] = Review(self.clock() + TTL, *fields)
            elif (item.box, item.reply_hash, item.drop_hash) != fields:
                return 409, None
            return 200, None
        if item is None:
            return 404, None
        if op == "get":
            return 200, {"box": item.box}
        digest = hashlib.sha256(data["secret"].encode("ascii")).hexdigest()
        expected = item.reply_hash if op == "reply" else item.drop_hash
        if not hmac.compare_digest(digest, expected):
            return 403, None
        if op == "reply":
            if item.answer is not None and item.answer != data["box"]:
                return 409, None
            item.answer = data["box"]
        elif op == "poll":
            return 200, {"box": item.answer}
        elif op == "drop":
            del self.reviews[key]
        return 200, None


class Handler(BaseHTTPRequestHandler):
    server: Relay
    timeout = 5

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(405 if code == 501 else code)

    def respond(self, status, payload=None):
        body = json.dumps(payload or {"ok": status == 200}).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_POST(self):
        admitted = self.server.admit()
        lengths = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(lengths) != 1
            or not re.fullmatch("[0-9]+", lengths[0])
        ):
            return self.respond(400)
        if len(lengths[0]) > 7 or (length := int(lengths[0])) > MAX_BODY:
            return self.respond(413)
        # The proxy buffers the bounded POST. Consume it before replying so a
        # close with unread bytes cannot turn an explicit rejection into a reset.
        raw = self.rfile.read(length)
        if not admitted:
            return self.respond(429)
        if self.path != API:
            return self.respond(404)
        if self.headers.get_all("Origin", []) not in ([], [ORIGIN]):
            return self.respond(403)
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or self.headers.get_content_type() != "application/json":
            return self.respond(415)
        # Reject arrays, nested containers and excessive fields before allocating
        # arbitrary JSON trees. The wire protocol is a flat object of <= 5 strings.
        if (
            len(raw) != length
            or b"[" in raw
            or raw.count(b"{") != 1
            or raw.count(b'"') > 20
        ):
            return self.respond(400)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=envelope)
        except ValueError:
            return self.respond(400)
        if not isinstance(data, dict):
            return self.respond(400)
        self.respond(*self.server.exchange(data))


def make_server(address=("127.0.0.1", 8788), **options):
    return Relay(address, **options)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    with make_server((args.bind, args.port)) as relay:
        relay.serve_forever()
