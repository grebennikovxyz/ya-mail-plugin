import json
import ssl
from unittest.mock import MagicMock

import pytest
from conftest import Vault
from imapclient.exceptions import LoginError
from ya_mail import accounts, transport

EMAIL = "office@example.org"
PASSWORD = ' a b"c%!# '
SETTINGS = {
    "host": "imap.example.org",
    "port": 1993,
    "security": "tls",
    "login": "mailuser",
}


@pytest.fixture
def network(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    imap, smtp, implicit = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(transport, "IMAPClient", imap)
    monkeypatch.setattr(transport.smtplib, "SMTP", smtp)
    monkeypatch.setattr(transport.smtplib, "SMTP_SSL", implicit)
    return imap, smtp, implicit


def test_private_profile_reopens_on_selected_server_only(network):
    imap, smtp, implicit = network
    transport.connect(EMAIL, PASSWORD, "organize", settings=SETTINGS)
    a = accounts.current(EMAIL, "organize")
    assert a.login == "mailuser" and a.password == PASSWORD
    assert PASSWORD not in repr(a)
    with transport.mailbox(a):
        pass
    assert imap.call_count == 2
    for call in imap.call_args_list:
        assert call.args == ("imap.example.org",)
        assert call.kwargs["port"] == 1993 and call.kwargs["ssl"]
        ctx = call.kwargs["ssl_context"]
        assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    imap.return_value.__enter__.return_value.login.assert_called_with(
        "mailuser", PASSWORD
    )
    assert not smtp.called and not implicit.called
    assert "mailuser" not in json.dumps(accounts.profiles())
    assert accounts.profiles()[0]["provider"] == "imap"
    with pytest.raises(accounts.Problem):
        accounts.current(EMAIL, "send")
    with pytest.raises(accounts.Problem), transport.outgoing(a):
        pass
    assert not implicit.called and not smtp.called
    with accounts.database() as db:
        assert "mailuser" not in "\n".join(db.iterdump())


def test_starttls_before_login_and_reuse_for_delivery(network):
    imap, smtp, implicit = network
    config = dict(
        SETTINGS,
        security="starttls",
        port=143,
        login="",
        smtp_host="send.example.org",
        smtp_port=587,
        smtp_security="starttls",
    )
    transport.connect(EMAIL, PASSWORD, "send", settings=config)
    with transport.outgoing(accounts.current(EMAIL, "send")):
        pass
    assert not implicit.called
    assert smtp.call_count == 2 and smtp.call_args.args == ("send.example.org", 587)
    assert imap.call_args.kwargs["ssl"] is False
    for conn in (imap, smtp):
        active = conn.return_value.__enter__.return_value
        assert [call[0] for call in active.method_calls][:2] == ["starttls", "login"]
        assert next(iter(active.starttls.call_args.kwargs.values())).check_hostname
        active.login.assert_called_with(EMAIL, PASSWORD)


def test_no_downgrade_or_partial_save(network):
    imap, _smtp, _implicit = network
    conn = imap.return_value.__enter__.return_value
    conn.starttls.side_effect = ssl.SSLError("private")
    with pytest.raises(accounts.Problem) as failed:
        transport.connect(
            EMAIL, PASSWORD, "read", settings=dict(SETTINGS, security="starttls")
        )
    assert "private" not in str(failed.value) and not conn.login.called
    conn.login.side_effect = LoginError(PASSWORD)
    with pytest.raises(accounts.Problem) as failed:
        transport.connect(EMAIL, PASSWORD, "read", settings=SETTINGS)
    assert "Яндекс" not in str(failed.value) and PASSWORD not in str(failed.value)
    assert not accounts.profiles()


@pytest.mark.parametrize(
    "bad",
    [
        {"host": "imap://host"},
        {"host": ""},
        {"host": "user@host"},
        {"host": "mail:993"},
        {"port": 0},
        {"port": True},
        {"port": 65536},
        {"login": "bad\r\nLOGIN"},
        {"security": "plain"},
        {"host": "foo.invalid/path"},
    ],
)
def test_invalid_settings_never_open_connection(network, bad):
    with pytest.raises(accounts.Problem):
        transport.connect(EMAIL, PASSWORD, "read", settings={**SETTINGS, **bad})
    assert not network[0].called


def test_no_fallback_smtp_or_cross_provider_replacement(network):
    imap, smtp, implicit = network
    with pytest.raises(accounts.Problem, match="SMTP"):
        transport.connect(EMAIL, PASSWORD, "send", settings=SETTINGS)
    assert not implicit.called and not smtp.called
    transport.connect(EMAIL, "a b c", "read")
    assert accounts.current(EMAIL).password == "abc"
    imap.reset_mock()
    with pytest.raises(accounts.Problem):
        transport.connect(EMAIL, PASSWORD, "read", settings=SETTINGS)
    assert not imap.called
    assert accounts.current(EMAIL).password == "abc"
    accounts.forget(EMAIL)
    transport.connect(EMAIL, PASSWORD, "read", settings=SETTINGS)
    imap.reset_mock()
    with pytest.raises(accounts.Problem):
        transport.connect(EMAIL, "abc", "read")
    with pytest.raises(accounts.Problem):
        transport.connect(
            EMAIL, PASSWORD, "read", settings=dict(SETTINGS, host="elsewhere.test")
        )
    assert not imap.called and not implicit.called and not smtp.called
    transport.connect(EMAIL, "changed!", "read", settings=SETTINGS)
    assert accounts.current(EMAIL).password == "changed!"
