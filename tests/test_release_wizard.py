from pathlib import Path
from unittest.mock import MagicMock

import pytest
from imapclient.exceptions import LoginError
from ya_mail import accounts, pairing, transport
from ya_mail.plugin_catalog import catalog


def test_wizard_links_and_app_password_guidance():
    assert catalog.guide == "https://plugins.grebennikov.xyz/ya-ma/"
    assert pairing.FORM == "https://plugins.grebennikov.xyz/ya-ma"
    assert pairing.DIRECT_FORM == catalog.guide + "connect/"
    html = (Path(__file__).parents[1] / "docs" / "index.html").read_text("utf-8")
    for expected in (
        "С сервера imap.yandex.ru по протоколу IMAP",
        "Пароли приложений и OAuth-токены",
        "connect-src 'none'",
        "form-action 'none'",
    ):
        assert expected in html


def test_login_error_guides_to_account_settings(monkeypatch):
    fake = MagicMock()
    fake.return_value.__enter__.return_value.login.side_effect = LoginError("masked")
    monkeypatch.setattr(transport, "IMAPClient", fake)
    with pytest.raises(
        accounts.Problem, match="Пароли приложений и OAuth-токены"
    ) as exc:
        transport.verify("qa@example.org", "fixture", "read")
    assert "https://mail.yandex.ru/#setup/client" in str(exc.value)
    assert "masked" not in str(exc.value)
