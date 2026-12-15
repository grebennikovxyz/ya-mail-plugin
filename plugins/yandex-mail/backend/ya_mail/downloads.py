"""Short-lived, in-process attachment pages. No attachment bytes on disk."""

import base64
from threading import Lock, Timer, current_thread

from . import accounts, folders, mail
from .accounts import Problem

_lock = Lock()
_cache = {}
_ttl = 120


def _remove_locked(key):
    saved = _cache.pop(key, None)
    if saved:
        saved[1].cancel()


def _expire(key):
    with _lock:
        if key in _cache and _cache[key][1] is current_thread():
            _remove_locked(key)


def page(client, account, ref, part, offset, count):
    # Scope to the actual saved connection too; reconnecting invalidates old data.
    connection = accounts.connection_id(account)
    key = (accounts.DATA, connection, ref.model_dump_json(), part)
    with _lock:
        entry = _cache[key][0] if key in _cache else None
    cached = entry is not None
    if entry is not None:
        mail.checked_folder(client, ref, account)
        if ref.uid not in client.get_flags([ref.uid]):
            with _lock:
                _remove_locked(key)
            raise Problem("Письмо перемещено или удалено. Повторите поиск.")
    else:
        msg = mail.raw_message(client, ref, account)
        item = next(
            (p for n, p in mail.numbered_parts(msg, include_inline=True) if n == part),
            None,
        )
        if item is None:
            raise Problem("Вложение не найдено.")
        data = mail.attachment_content(item)
        entry = (item.get_filename(), item.get_content_type(), data)
    try:
        folders.allow(account.email, ref.folder, client)
        if accounts.connection_id(account) != connection:
            raise Problem("Подключение изменилось. Повторите поиск.")
    except Problem:
        with _lock:
            _remove_locked(key)
        raise
    name, mime, data = entry
    end = offset + count
    if not cached and end < len(data) <= mail.MAX_MESSAGE:
        with _lock:
            _remove_locked(key)
            while _cache and (
                len(_cache) >= 8
                or sum(len(v[0][2]) for v in _cache.values()) + len(data)
                > mail.MAX_MESSAGE
            ):
                _remove_locked(next(iter(_cache)))
            expiry = Timer(_ttl, _expire, (key,))
            _cache[key] = (entry, expiry)
            expiry.daemon = True
            expiry.start()
    elif end >= len(data):
        with _lock:
            _remove_locked(key)
    return {
        "name": name,
        "type": mime,
        "size": len(data),
        "base64": base64.b64encode(data[offset:end]).decode(),
        "next_offset": end if end < len(data) else None,
    }
