"""Owner enrollment and authenticated send decisions via an opaque relay."""

import base64
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import accounts
from .accounts import Problem

HOST = "ya-ma-approve.grebennikov.xyz"
PATH = "/ya-ma/approve/"
FORM = f"https://{HOST}{PATH}"
TTL = 600
MAX_BOX = 4 * 1024 * 1024
INVALID = "Не удалось проверить подтверждение на телефоне."
UNAVAILABLE = "Сервис подтверждений временно недоступен."
STORAGE = "Проверьте хранилище привязки телефона и права доступа к нему."
EXISTS = "Телефон уже привязан. Для замены сначала отзовите привязку."


class TemporaryError(Problem):
    """The same operation may be retried until the original deadline."""


def _terminal():
    output = sys.stdout
    if not all(stream and stream.isatty() for stream in (sys.stdin, output)):
        raise Problem(
            "Управляйте привязкой только в личном терминале без перенаправления."
        )
    return output


def _path():
    directory = accounts.DATA / "approval"
    # Python 3.13 also applies an owner-only ACL to new 0700 directories on Windows.
    for parent in (accounts.DATA, directory):
        parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or parent.is_junction():
            raise Problem(STORAGE)
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise Problem(STORAGE)
    return directory / "phone.key"


def _device():
    try:
        path = _path()
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise Problem(STORAGE)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as f:
            info = os.fstat(f.fileno())
            if os.name == "posix" and (
                info.st_uid != os.getuid() or info.st_mode & 0o077
            ):
                raise Problem(STORAGE)
            raw = f.read(49)
        if len(raw) != 48:
            raise Problem(STORAGE)
        return raw[:16].hex(), raw[16:]
    except OSError:
        raise Problem(STORAGE) from None


def _enroll(device_id, key):
    tmp = None
    try:
        path = _path()
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as f:
                tmp = Path(f.name)
                f.write(bytes.fromhex(device_id) + key)
                f.flush()
                os.fsync(f.fileno())
            # Only Windows rename fails if a concurrent enrollment already exists.
            if os.name == "nt":
                tmp.rename(path)
            else:
                os.link(tmp, path)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)
    except FileExistsError:
        raise Problem(EXISTS) from None
    except OSError:
        raise Problem(STORAGE) from None


def paired() -> str | None:
    device = _device()
    return device[0] if device else None


def revoke() -> bool:
    _terminal()
    try:
        _path().unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        raise Problem(STORAGE) from None


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(text):
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,4096}", text):
        raise Problem(INVALID)
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise Problem(INVALID) from None
    if _encode(raw) != text:
        raise Problem(INVALID)
    return raw


def _hash(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def _data(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Problem(INVALID) from None
    if not isinstance(data, dict):
        raise Problem(INVALID)
    return data


def _post(op, request_id, **fields):
    body = json.dumps({"op": op, "id": request_id, **fields}).encode()
    try:
        with closing(HTTPSConnection(HOST, timeout=6)) as conn:
            conn.request(
                "POST", PATH + "api", body, {"Content-Type": "application/json"}
            )
            response = conn.getresponse()
            if response.status == 429 or 500 <= response.status < 600:
                raise TemporaryError(UNAVAILABLE)
            if response.status != 200:
                raise Problem(INVALID)
            raw = response.read(8193)
    except (OSError, HTTPException):
        raise TemporaryError(UNAVAILABLE) from None
    if len(raw) > 8192:
        raise Problem(INVALID)
    result = _data(raw)
    if op == "poll" and result.keys() == {"box"}:
        return result["box"]
    if op != "poll" and result.get("ok") is True:
        return None
    raise Problem(INVALID)


def _check_time(expires):
    now = time.time()
    if type(expires) is not int or not now < expires <= now + TTL:
        raise Problem("Срок подтверждения истёк или указан неверно.")


def _ticket(key, request_id, data):
    reply = secrets.token_urlsafe(32)
    iv = secrets.token_bytes(12)
    aad = f"ya-ma/1/{request_id}/request".encode()
    raw = json.dumps({**data, "reply": reply}, ensure_ascii=False).encode()
    box = _encode(iv + AESGCM(key).encrypt(iv, raw, aad))
    if len(box) > MAX_BOX:
        raise Problem("Письмо слишком большое для подтверждения на телефоне.")
    return {
        "id": request_id,
        "expires": data["expires"],
        "drop": secrets.token_urlsafe(32),
        "reply_hash": _hash(reply),
        "box": box,
    }


def _put(ticket):
    _post(
        "put",
        ticket["id"],
        box=ticket["box"],
        reply_hash=ticket["reply_hash"],
        drop_hash=_hash(ticket["drop"]),
    )


def _response(ticket, key, kind):
    _check_time(ticket["expires"])
    box = _post("poll", ticket["id"], secret=ticket["drop"])
    _check_time(ticket["expires"])
    if box is None:
        return None
    raw = _decode(box)
    aad = f"ya-ma/1/{ticket['id']}/response".encode()
    try:
        data = _data(AESGCM(key).decrypt(raw[:12], raw[12:], aad))
    except (InvalidTag, ValueError):
        raise Problem(INVALID) from None
    if (
        data.get("kind") != kind
        or type(data.get("expires")) is not int
        or data["expires"] != ticket["expires"]
    ):
        raise Problem(INVALID)
    return data


def drop(ticket):
    """Best effort. The relay also expires abandoned records independently."""
    try:
        _post("drop", ticket["id"], secret=ticket["drop"])
    except Problem:
        pass


def pair() -> str:
    _terminal()
    if paired():
        raise Problem(EXISTS)
    request_id = secrets.token_hex(16)
    key = secrets.token_bytes(32)
    deadline = time.monotonic() + TTL
    ticket = _ticket(
        key, request_id, {"kind": "pair", "expires": int(time.time()) + TTL}
    )
    try:
        _put(ticket)
        print(
            "Откройте ссылку на своём телефоне в течение 10 минут. "
            "Никому её не передавайте и не вставляйте в чат.",
            f"{FORM}#pair.{request_id}.{_encode(key)}",
            sep="\n",
            flush=True,
            file=_terminal(),
        )
        while time.monotonic() < deadline:
            try:
                data = _response(ticket, key, "pair")
            except TemporaryError:
                data = None
            if data is not None:
                device_key = _decode(data.get("key"))
                if len(device_key) != 32 or data.keys() != {"key", "kind", "expires"}:
                    raise Problem(INVALID)
                _enroll(request_id, device_key)
                return request_id
            time.sleep(2)
        raise Problem("Срок привязки истёк.")
    finally:
        drop(ticket)


def _review_key(device_id, request_id, digest, expires):
    _check_time(expires)
    if not (
        isinstance(request_id, str)
        and re.fullmatch("[0-9a-f]{32}", request_id)
        and isinstance(digest, str)
        and re.fullmatch("[0-9a-f]{64}", digest)
    ):
        raise Problem(INVALID)
    device = _device()
    if device is None or device[0] != device_id:
        raise Problem("Привязка телефона изменилась. Отправка остановлена.")
    return device[1]


def make_ticket(device_id: str, id: str, preview: dict) -> dict:
    """Build private queue data offline. Only url may be shared with the client."""
    if preview.get("kind") != "review":
        raise Problem(INVALID)
    digest = preview.get("digest")
    key = _review_key(device_id, id, digest, preview.get("expires"))
    return {
        **_ticket(key, id, preview),
        "url": f"{FORM}#open.{device_id}.{id}",
        "device_id": device_id,
        "digest": digest,
    }


def _ticket_key(ticket):
    return _review_key(
        ticket["device_id"], ticket["id"], ticket["digest"], ticket["expires"]
    )


def publish(ticket: dict) -> None:
    _ticket_key(ticket)
    _put(ticket)


def poll(ticket: dict) -> str | None:
    key = _ticket_key(ticket)
    data = _response(ticket, key, "review")
    if data is None:
        return None
    if (
        data.keys() != {"kind", "expires", "digest", "decision"}
        or data["digest"] != ticket["digest"]
        or data["decision"] not in ("send", "cancel")
        or _ticket_key(ticket) != key
    ):
        raise Problem(INVALID)
    return data["decision"]
