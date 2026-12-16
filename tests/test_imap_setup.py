import base64
import json
import os
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from conftest import Vault
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from ya_mail import accounts, pairing, server, transport


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def seal(fragment, address, password, mode="read"):
    data = json.loads(decode(fragment.removeprefix("imap.")))
    ticket = data["id"]
    key = serialization.load_der_public_key(decode(data["key"]))
    secret = AESGCM.generate_key(256)
    nonce = os.urandom(12)
    label = ("Ya-Ma/2:" + ticket).encode()
    wrapped = key.encrypt(
        secret,
        padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label
        ),
    )
    payload = json.dumps(
        [mode, password, False, address, {"host": "mx.example.org"}]
    ).encode()
    encrypted = AESGCM(secret).encrypt(nonce, payload, label)
    return f"YM2.{ticket}.{pairing.encode(wrapped)}.{pairing.encode(nonce + encrypted)}"


def test_imap_open_from_chat_without_sharing_password_or_address(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    imap = MagicMock()
    monkeypatch.setattr(transport, "IMAPClient", imap)
    info = server.begin_imap_connection()
    fragment = urlsplit(info["url"]).fragment
    assert (
        info["fallback_url"]
        == "https://grebennikovxyz.github.io/ya-mail-plugin/#" + fragment
    )
    assert fragment.startswith("imap.") and "Яндекс ID" not in info["instructions"]
    email = "qa@example.org"
    password = ' x!?# "' * 60
    code = seal(fragment, email, password)
    with pytest.raises(accounts.Problem):
        pairing.finish(code[:-4] + "AA")
    assert not imap.called
    result = server.finish_mailbox_connection(code)
    assert result["connected"] and result["account"] == email
    assert password not in json.dumps(result)
    assert accounts.current(email).password == password
    with pytest.raises(accounts.Problem):
        pairing.finish(code)
    assert imap.call_count == 1


def test_session_cannot_switch_provider_or_bound_address(monkeypatch):
    imap = MagicMock()
    monkeypatch.setattr(transport, "IMAPClient", imap)
    email = "qa@example.org"
    for info, other in [
        (server.begin_mailbox_connection(email), email),
        (server.begin_imap_connection(email), "other@example.org"),
    ]:
        with pytest.raises(accounts.Problem):
            pairing.finish(seal(urlsplit(info["url"]).fragment, other, "test!"))
    assert not imap.called
    assert not accounts.profiles()


def test_connect_imap_uses_local_browser_without_yandex(monkeypatch):
    import sys

    from ya_mail import cli, web_wizard
    from ya_mail.plugin_catalog import catalog

    calls = []
    monkeypatch.setattr(sys, "argv", ["ya-mail", "connect", "--imap", "--port", "8788"])
    monkeypatch.setattr(catalog, "record_launch", lambda *a: None)
    monkeypatch.setattr(
        web_wizard, "serve", lambda port, **kw: calls.append((port, kw))
    )
    cli.main()
    assert calls == [(8788, {"imap": True})]
