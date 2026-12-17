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


def seal(fragment, address, password, mode="read", settings=None):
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
        [mode, password, False, address, settings or {"host": "mx.example.org"}]
    ).encode()
    encrypted = AESGCM(secret).encrypt(nonce, payload, label)
    return f"YM2.{ticket}.{pairing.encode(wrapped)}.{pairing.encode(nonce + encrypted)}"


def test_plugin_pairing_uses_ya_ma_codes_and_never_echoes_password(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    monkeypatch.setattr(transport, "IMAPClient", MagicMock())
    session = server.begin_plugin_connection()
    assert (
        session["status"] == "key_required"
        and session["next_tool"] == "finish_plugin_connection"
    )
    assert session["url"].startswith(pairing.FORM + "#imap.")
    bad = server.finish_plugin_connection("wrong-password")
    assert bad["status"] == "connection_failed" and "wrong-password" not in str(bad)
    code = seal(urlsplit(session["url"]).fragment, "qa@example.org", "fixture")
    assert server.finish_plugin_connection(code)["status"] == "connected"
    assert server.finish_plugin_connection(code)["status"] == "connection_failed"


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


def test_imap_preset_uses_native_yandex_and_rejects_overrides(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    imap = MagicMock()
    monkeypatch.setattr(transport, "IMAPClient", imap)
    email = "qa@example.org"
    fragment = urlsplit(server.begin_imap_connection(email)["url"]).fragment
    preset = {"preset": "yandex"}
    with pytest.raises(accounts.Problem):
        pairing.finish(
            seal(
                fragment,
                email,
                "fixture",
                settings={**preset, "host": "mx.example.org"},
            )
        )
    assert not imap.called
    assert pairing.finish(seal(fragment, email, "test pass", settings=preset))[
        "connected"
    ]
    account = accounts.current(email)
    assert account.settings is None and account.password == "testpass"
    assert imap.call_args.args[0] == "imap.yandex.ru"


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


@pytest.mark.parametrize("choice", ["", "нет", "ошибка"])
def test_terminal_requires_explicit_opt_out_of_yandex(monkeypatch, choice):
    from ya_mail import wizard

    connect = MagicMock()
    password = MagicMock(return_value="fixture")
    email = "qa@example.org"
    answers = iter([choice, email, "", "imap.example.org", "", "", ""])
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(wizard.getpass, "getpass", password)
    monkeypatch.setattr(wizard, "connect", connect)
    if choice == "ошибка":
        with pytest.raises(accounts.Problem):
            wizard.terminal(imap=True)
        password.assert_not_called()
        connect.assert_not_called()
        return
    wizard.terminal(imap=True)
    if not choice:
        connect.assert_called_once_with(email, "fixture", "read")
        assert "приложения" in password.call_args.args[0]
    else:
        assert connect.call_args.kwargs["settings"]["host"] == "imap.example.org"


@pytest.mark.parametrize("imap", [False, True])
@pytest.mark.parametrize("web", [False, True])
def test_connect_uses_hosted_form_even_on_desktop(monkeypatch, capsys, imap, web):
    import getpass
    import sys
    import webbrowser

    from ya_mail import cli, web_wizard
    from ya_mail.plugin_catalog import catalog

    args = ["ya-mail", "connect"]
    if imap:
        args.append("--imap")
    if web:
        args.append("--web")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(catalog, "record_launch", lambda *a: None)
    monkeypatch.setattr(web_wizard, "serve", lambda *a, **kw: pytest.fail("loopback"))
    monkeypatch.setattr(
        "builtins.input",
        lambda _: (
            "qa@example.org"
            if not imap
            else pytest.fail("IMAP address belongs in form")
        ),
    )
    browser = MagicMock(return_value=True)
    monkeypatch.setattr(webbrowser, "open", browser)
    prefix = "YM2" if imap else "YM1"
    read_code = MagicMock(return_value=prefix + ".fixture")
    monkeypatch.setattr(getpass, "getpass", read_code)
    finish = MagicMock(return_value={"account": "qa@example.org"})
    monkeypatch.setattr(pairing, "finish", finish)
    cli.main()
    browser.assert_called_once()
    url = browser.call_args.args[0]
    assert url.split("#")[0] == "https://plugins.grebennikov.xyz/ya-ma"
    assert urlsplit(url).fragment.startswith("imap.") is imap
    assert prefix in read_code.call_args.args[0]
    finish.assert_called_once_with(prefix + ".fixture")
    output = capsys.readouterr().out
    assert url in output and "127.0.0.1" not in output
    if imap:
        assert pairing.IMAP_FALLBACK in output


def test_connect_imap_explicit_port_uses_local_browser(monkeypatch):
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
