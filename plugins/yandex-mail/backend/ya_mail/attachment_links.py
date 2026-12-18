"""Short-lived, one-use downloads for a local stdio session."""

import secrets
import socket
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from threading import BoundedSemaphore, Thread, Timer
from time import monotonic
from urllib.parse import quote

from . import accounts, folders, mail
from .accounts import Problem
from .mail import Ref
from .routing import attachment_name
from .transport import mailbox

_ttl = 120
_slots = BoundedSemaphore(4)


@contextmanager
def _source(ref, expected=None):
    if expected is not None and accounts.DATA != expected[0]:
        raise Problem("Профиль изменился. Повторите поиск.")
    account = accounts.current(ref.account)
    identity = accounts.DATA, accounts.connection_id(account)
    if expected is not None and expected != identity:
        raise Problem("Подключение изменилось. Повторите поиск.")
    folders.allow(account.email, ref.folder)
    with mailbox(account) as client:
        yield client, account, identity
        folders.allow(account.email, ref.folder, client)
    folders.allow(account.email, ref.folder)
    if identity != (accounts.DATA, accounts.connection_id(account)):
        raise Problem("Подключение изменилось. Повторите поиск.")


def _attachment(ref, part):
    with _source(ref) as (client, account, identity):
        msg = mail.raw_message(client, ref, account)
        for number, item in mail.numbered_parts(msg, include_inline=True):
            if part == number:
                data = mail.attachment_content(item)
                if len(data) > mail.MAX_MESSAGE:
                    raise Problem("Вложение больше 32 МиБ.")
                return identity, attachment_name(item), data
        raise Problem("Вложение не найдено.")


class _Request(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass  # Never log the capability, including malformed requests.

    def send_error(self, code, *args, **kwargs):
        self.respond(404)

    def respond(self, status, data=b""):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Type", "application/octet-stream")
        if status == 200:
            filename = quote(self.server.name, safe="")
            self.send_header(
                "Content-Disposition",
                f"""attachment; filename="attachment"; filename*=UTF-8''{filename}""",
            )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        link = self.server
        if (
            self.headers.get_all("Host") != [link.host]
            or self.request_version not in ("HTTP/1.0", "HTTP/1.1")
            or not secrets.compare_digest(
                self.raw_requestline,
                f"GET {link.path} {self.request_version}\r\n".encode(),
            )
            or monotonic() >= link.deadline
        ):
            return self.respond(404)

        # One synchronous accept loop; consume before rechecking or writing bytes.
        link.server_close()
        try:
            ref = link.ref
            with _source(ref, link.identity) as (client, account, _):
                mail.checked_folder(client, ref, account)
                flags = client.get_flags([ref.uid]).get(ref.uid)
                present = flags is not None and not any(f.lower() == rb"\deleted" for f in flags)
        except Exception:  # noqa: BLE001 - never expose provider or vault errors over HTTP
            present = False
        if monotonic() < link.deadline:
            if present:
                self.respond(200, link.data)
            else:
                self.respond(404)


class _Link(TCPServer):
    active = None

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        pass  # A disconnected client must not print a traceback.

    def expire(self):
        self.data = b""
        # A per-read timeout alone can be kept alive by a trickle of bytes.
        client = self.active
        if client is not None:
            with suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)

    def finish_request(self, request, client_address):
        self.active = request
        try:
            if monotonic() < self.deadline:
                super().finish_request(request, client_address)
        finally:
            self.active = None

    def serve(self):
        timer = Timer(self.deadline - monotonic(), self.expire)
        try:
            with self:
                timer.start()
                while self.fileno() >= 0:
                    self.timeout = self.deadline - monotonic()
                    if self.timeout <= 0:
                        break
                    self.handle_request()
        finally:
            timer.cancel()
            self.data = b""
            _slots.release()


def create_attachment_link(ref: Ref, part: int) -> dict:
    """Issue a one-use loopback download without retaining an account password."""
    if not _slots.acquire(blocking=False):
        raise Problem(
            "Уже выданы четыре ссылки. Скачайте файл или дождитесь истечения срока."
        )
    link = None
    try:
        ref = ref.model_copy()
        identity, name, data = _attachment(ref, part)
        link = _Link(("127.0.0.1", 0), _Request)
        link.ref, link.identity = ref, identity
        link.name, link.data = name, data
        link.host = f"127.0.0.1:{link.server_address[1]}"
        link.path = "/" + secrets.token_urlsafe(32)
        link.deadline = monotonic() + _ttl
        Thread(target=link.serve, daemon=True).start()
    except BaseException:
        if link is not None:
            link.server_close()
        _slots.release()
        raise
    return {
        "url": f"http://{link.host}{link.path}",
        "name": name,
        "size": len(data),
        "expires_in_seconds": _ttl,
        "single_use": True,
        "local_only": True,
    }
