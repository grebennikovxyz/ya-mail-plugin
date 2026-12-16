import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import pytest
from conftest import Vault
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from ya_mail import accounts, chat_setup, pairing, server


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue(email="qa@example.org"):
    link = chat_setup.begin(email, False)["url"]
    data = json.loads(decode(urlsplit(link).fragment))
    key = serialization.load_der_public_key(decode(data["key"]))
    return data, key


def seal(data, key, email=None):
    label = f"Ya-Ma/1:{data['id']}:{email or data['email']}".encode()
    encrypted = key.encrypt(
        b'["read","fixturepassword",false]',
        padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label
        ),
    )
    return f"YM1.{data['id']}.{pairing.encode(encrypted)}"


def test_personal_link_uses_ya_ma_form_with_fragment_only():
    result = server.begin_mailbox_connection("qa@example.org")
    url = result["url"]
    base, fragment = url.split("#", 1)
    assert base == "https://plugins.grebennikov.xyz/ya-ma"
    assert result["fallback_url"] == base + "/connect/#" + fragment
    assert json.loads(decode(fragment))["email"] == "qa@example.org"


@pytest.mark.parametrize("imap", [True, False])
def test_same_device_keeps_hosted_wizard(monkeypatch, imap):
    def forbid_worker(*args, **kwargs):
        pytest.fail("An agent on the same machine must not spawn a server")

    monkeypatch.setattr(chat_setup.subprocess, "Popen", forbid_worker)
    tool = server.begin_imap_connection if imap else server.begin_mailbox_connection
    result = tool("qa@example.org", same_device=True)
    assert result["url"].split("#")[0] == "https://plugins.grebennikov.xyz/ya-ma"
    assert "pairing_code" not in result
    assert result["next_tool"] == "finish_mailbox_connection"


def test_parallel_redeem_checks_provider_once_and_releases_after_failure(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    started = threading.Event()
    resume = threading.Event()
    checks = []

    def verify(email, password, mode):
        checks.append(email)
        if len(checks) == 1:
            started.set()
            assert resume.wait(15)
            raise accounts.Problem("temporary failure")
        return accounts.Account(email, mode, password)

    monkeypatch.setattr(pairing, "verify", verify)
    code = seal(*issue())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(pairing.finish, code)
        assert started.wait(10)
        try:
            second = pool.submit(pairing.finish, code)
            with pytest.raises(accounts.Problem, match="выполняется"):
                second.result(timeout=5)
        finally:
            resume.set()
        with pytest.raises(accounts.Problem, match="temporary failure"):
            first.result(timeout=5)
    assert checks == ["qa@example.org"]
    assert pairing.finish(code)["connected"]
    assert len(checks) == 2


def test_reconnect_keeps_new_access_and_retries_only_retired_secret(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    accounts.save(accounts.Account("qa@example.org", "send", "old-pass"))
    previous = next(iter(vault.records))
    monkeypatch.setattr(
        pairing,
        "verify",
        lambda email, password, mode: accounts.Account(email, mode, password),
    )
    code = seal(*issue())

    def unavailable(*args):
        raise OSError("fault containing old-pass")

    with monkeypatch.context() as fault:
        fault.setattr(vault, "delete_password", unavailable)
        result = pairing.finish(code)
    assert result["connected"] is True and result["cleanup_pending"] is True
    assert "old-pass" not in json.dumps(result) and "fixturepassword" not in json.dumps(
        result
    )
    assert accounts.current("qa@example.org").password == "fixturepassword"
    with pytest.raises(accounts.Problem):
        pairing.finish(code)
    assert len(vault.records) == 2
    assert accounts.retry_vault_cleanup() == 0
    assert previous not in vault.records and len(vault.records) == 1
    assert accounts.retry_vault_cleanup() == 0
    assert accounts.current("qa@example.org").password == "fixturepassword"


def test_expired_claim_can_be_replaced_and_late_attempt_cannot_commit(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(accounts, "vault", lambda: vault)
    code = seal(*issue())
    attempts = []

    def verify(email, password, mode):
        attempts.append(email)
        if len(attempts) == 1:
            with accounts.database() as db:
                db.execute("UPDATE pairing_claims SET expires=0")
            assert pairing.finish(code)["connected"]
            return accounts.Account(email, mode, "late")
        return accounts.Account(email, mode, password)

    monkeypatch.setattr(pairing, "verify", verify)
    with pytest.raises(accounts.Problem):
        pairing.finish(code)
    assert len(attempts) == 2 and len(vault.records) == 1
    assert accounts.current("qa@example.org").password == "fixturepassword"


def test_disconnect_invalidates_other_open_pairings(env, monkeypatch):
    acc, _ = env
    code = seal(*issue(acc.email))
    accounts.forget(acc.email)
    monkeypatch.setattr(
        pairing, "verify", lambda *a: pytest.fail("disconnected ticket reused")
    )
    with pytest.raises(accounts.Problem):
        pairing.finish(code)


def test_encrypted_pairing_binding_expiry_and_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "DATA", tmp_path)
    calls = []

    def verify(email, password, mode):
        calls.append((email, password, mode))
        if len(calls) == 1:
            raise accounts.Problem("temporary failure")
        return accounts.Account(email, mode, password)

    monkeypatch.setattr(pairing, "verify", verify)

    class Vault:
        def set_password(self, *args):
            pass

    monkeypatch.setattr(accounts, "vault", Vault)
    data, key = issue()
    code = seal(data, key)
    with pytest.raises(accounts.Problem):
        pairing.finish(seal(data, key, "other@example.org"))
    assert not calls and "fixturepassword" not in code
    with pytest.raises(accounts.Problem, match="temporary failure"):
        pairing.finish(code)
    assert pairing.finish(code) == {
        "account": "qa@example.org",
        "mode": "read",
        "connected": True,
    }
    assert calls == [("qa@example.org", "fixturepassword", "read")] * 2
    with pytest.raises(accounts.Problem):
        pairing.finish(code)
    data, key = issue()
    with accounts.database() as db:
        db.execute("UPDATE mailbox_pairings SET expires=0")
    with pytest.raises(accounts.Problem):
        pairing.finish(seal(data, key))
    assert len(calls) == 2


def test_private_linux_storage(tmp_path, monkeypatch):
    import sys

    if sys.platform != "linux":
        pytest.skip("Linux headless storage")
    monkeypatch.setattr(accounts, "DATA", tmp_path)
    tmp_path.chmod(0o700)
    account = accounts.Account("qa@example.org", "read", "fixturepassword")
    accounts.save(account, local_store=True)
    assert accounts.current(account.email) == account
    with accounts.database() as db:
        record = db.execute("SELECT secret FROM accounts").fetchone()[0]
        assert record.startswith("local:") and account.password not in record
    assert (tmp_path / "mail-vault.key").stat().st_mode & 0o777 == 0o600
    accounts.forget(account.email)
    assert accounts.profiles() == []
