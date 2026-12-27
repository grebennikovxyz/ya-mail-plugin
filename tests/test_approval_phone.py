"""Synthetic phone, real envelopes and a stub at the HTTPS boundary."""

import base64
import hashlib
import json
import os
import re
import time
from http.client import HTTPSConnection
from io import BytesIO, StringIO
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from ya_mail import accounts
from ya_mail import approval_phone as phone

FORM = "https://ya-ma-approve.grebennikov.xyz/ya-ma/approve/"
KEY = bytes(range(32))
NOW = 1900000000
ID = "a" * 32
PREVIEW = {
    "kind": "review",
    "expires": NOW + 600,
    "digest": "c" * 64,
    "request_id": "invoice-11",
    "message_id": "<11@example.org>",
    "from": "qa@example.org",
    "to": ["contact@example.org"],
    "cc": [],
    "bcc": [],
    "subject": "Письмо",
    "text": "Только для получателя",
    "attachments": ["расчёт.pdf"],
    "warnings": [],
}
DECISION = {
    "kind": "review",
    "expires": NOW + 600,
    "digest": "c" * 64,
    "decision": "send",
}


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def request_data(put, key):
    assert put.keys() == {"op", "id", "box", "reply_hash", "drop_hash"}
    raw = decode(put["box"])
    aad = f"ya-ma/1/{put['id']}/request".encode()
    data = json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], aad))
    assert len(decode(data["reply"])) == 32
    assert hashlib.sha256(data["reply"].encode()).hexdigest() == put["reply_hash"]
    return data


def response_box(key, request_id, payload):
    iv = os.urandom(12)
    aad = f"ya-ma/1/{request_id}/response".encode()
    return encode(iv + AESGCM(key).encrypt(iv, json.dumps(payload).encode(), aad))


class Relay:
    def __init__(self):
        self.calls = []
        self.status = 200
        self.answer = lambda: None

    def respond(self, connection):
        body = connection.payload
        self.calls.append(body)
        if body["op"] == "put":
            self.put = body
            data = {"ok": True}
        else:
            assert body.keys() == {"op", "id", "secret"}
            assert body["id"] == self.put["id"]
            assert body["op"] in {"drop", "poll"}
            assert len(decode(body["secret"])) == 32
            assert (
                hashlib.sha256(body["secret"].encode()).hexdigest()
                == self.put["drop_hash"]
            )
            assert self.put["drop_hash"] != self.put["reply_hash"]
            data = {"box": self.answer()} if body["op"] == "poll" else {"ok": True}
        result = BytesIO(json.dumps(data).encode())
        result.status = self.status
        return result


@pytest.fixture(autouse=True)
def relay(monkeypatch, tmp_path):
    relay = Relay()

    def intercept(connection, method, url, body, headers):
        assert connection.host == "ya-ma-approve.grebennikov.xyz"
        assert method == "POST" and url == "/ya-ma/approve/api"
        assert headers["Content-Type"] == "application/json"
        connection.payload = json.loads(body)

    monkeypatch.setattr(HTTPSConnection, "request", intercept)
    monkeypatch.setattr(accounts, "DATA", tmp_path / "profile")
    monkeypatch.setattr(
        HTTPSConnection, "getresponse", lambda conn: relay.respond(conn)
    )
    monkeypatch.setattr(time, "time", lambda: NOW)
    relay.terminal = SimpleNamespace(stdin=StringIO(), stdout=StringIO())
    relay.terminal.stdin.isatty = relay.terminal.stdout.isatty = lambda: True
    monkeypatch.setattr(phone, "sys", relay.terminal)
    return relay


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_no_pairing_or_revocation_under_redirection(monkeypatch, stream, relay):
    monkeypatch.setattr(getattr(relay.terminal, stream), "isatty", lambda: False)
    with pytest.raises(accounts.Problem):
        phone.pair()
    with pytest.raises(accounts.Problem):
        phone.revoke()
    assert relay.calls == []
    assert relay.terminal.stdout.getvalue() == ""
    assert phone.paired() is None


def test_output_redirected_during_upload_never_receives_key(relay, monkeypatch):
    def redirect(connection):
        if connection.payload["op"] == "put":
            relay.terminal.stdout = StringIO()
        return relay.respond(connection)

    monkeypatch.setattr(HTTPSConnection, "getresponse", redirect)
    relay.answer = lambda: "malformed"
    with pytest.raises(accounts.Problem):
        phone.pair()
    assert relay.terminal.stdout.getvalue() == ""
    assert phone.paired() is None


def pair_device(relay, *, device_key=KEY):
    def answer():
        terminal = relay.terminal.stdout.getvalue()
        match = re.search(
            re.escape(FORM) + r"#pair\.([0-9a-f]{32})\.([\w-]{43})", terminal
        )
        assert match and match[1] == relay.put["id"]
        temp_key = decode(match[2])
        assert match[2] not in json.dumps(relay.calls)
        request = request_data(relay.put, temp_key)
        assert request == {
            "kind": "pair",
            "expires": NOW + 600,
            "reply": request["reply"],
        }
        reply = {
            "kind": "pair",
            "expires": request["expires"],
            "key": encode(device_key),
        }
        return response_box(temp_key, match[1], reply)

    relay.terminal.stdout.truncate(0)
    relay.terminal.stdout.seek(0)
    relay.answer = answer
    device_id = phone.pair()
    assert device_id == relay.put["id"] == phone.paired()
    assert relay.calls[-1]["op"] == "drop"
    assert encode(device_key) not in json.dumps(relay.calls)
    relay.answer = lambda: None
    return device_id


def test_enrollment_requires_private_link_and_explicit_revoke(relay):
    assert phone.paired() is None
    device = pair_device(relay)
    with pytest.raises(accounts.Problem):
        phone.pair()
    assert phone.paired() == device
    assert phone.revoke() is True
    assert phone.paired() is None
    assert phone.revoke() is False
    assert pair_device(relay) != device


def test_invalid_device_key_is_never_enrolled(relay):
    with pytest.raises(accounts.Problem):
        pair_device(relay, device_key=b"too short")
    assert phone.paired() is None
    assert relay.calls[-1]["op"] == "drop"


def test_concurrent_enrollment_after_initial_check_cannot_overwrite_key(
    relay, monkeypatch
):
    first = pair_device(relay)
    with monkeypatch.context() as patch:
        patch.setattr(phone, "paired", lambda: None)  # Stale check in second process.
        with pytest.raises(accounts.Problem):
            pair_device(relay, device_key=bytes(32))
    assert phone.paired() == first


@pytest.fixture
def ticket(relay):
    device = pair_device(relay)
    relay.calls.clear()
    data = phone.make_ticket(device, ID, PREVIEW)
    assert relay.calls == []
    assert data["url"] == f"{FORM}#open.{device}.{ID}"
    assert data["device_id"] == device and data["id"] == ID
    encoded = json.dumps(data, ensure_ascii=False)
    assert encode(KEY) not in encoded
    assert PREVIEW["text"] not in encoded and PREVIEW["from"] not in encoded
    return json.loads(encoded)


@pytest.mark.parametrize("decision", ["send", "cancel"])
def test_only_authenticated_device_decisions_work(ticket, relay, decision):
    phone.publish(ticket)
    phone.publish(ticket)
    assert relay.calls[0] == relay.calls[1]
    review = request_data(relay.put, KEY)
    assert review.pop("reply") not in json.dumps(ticket)
    assert review == PREVIEW
    assert phone.poll(ticket) is None
    relay.answer = lambda: response_box(KEY, ID, dict(DECISION, decision=decision))
    assert phone.poll(ticket) == decision
    phone.drop(ticket)
    assert relay.calls[-1]["op"] == "drop"


@pytest.mark.parametrize(
    "changes",
    [
        {"digest": "b" * 64},
        {"kind": "pair"},
        {"decision": "SEND"},
        {"decision": True},
        {"expires": NOW + 599},
        {"expires": float(NOW + 600)},
        {"other": "unexpected"},
    ],
)
def test_even_authentic_decision_must_match_ticket(ticket, relay, changes):
    phone.publish(ticket)
    relay.answer = lambda: response_box(KEY, ID, {**DECISION, **changes})
    with pytest.raises(accounts.Problem):
        phone.poll(ticket)


@pytest.mark.parametrize(
    "forgery",
    [
        "send",
        "A",
        True,
        DECISION,
        "x" * 4097,
        "x" * 9000,
        response_box(bytes(32), ID, DECISION),
        response_box(KEY, "f" * 32, DECISION),
        response_box(KEY, ID, DECISION) + "=",
    ],
)
def test_relay_cannot_authorize_send(ticket, relay, forgery):
    phone.publish(ticket)
    relay.answer = lambda: forgery
    with pytest.raises(accounts.Problem):
        phone.poll(ticket)


def test_ambiguous_relay_reply_is_rejected(ticket, relay, monkeypatch):
    def duplicate(connection):
        box = response_box(KEY, ID, DECISION)
        result = BytesIO(('{"box":null,"box":"' + box + '"}').encode())
        result.status = 200
        return result

    phone.publish(ticket)
    monkeypatch.setattr(HTTPSConnection, "getresponse", duplicate)
    with pytest.raises(accounts.Problem):
        phone.poll(ticket)


@pytest.mark.parametrize("change", ["expiry", "revocation"])
def test_recheck_after_network_delay(ticket, relay, monkeypatch, change):
    phone.publish(ticket)

    def delayed():
        if change == "expiry":
            monkeypatch.setattr(time, "time", lambda: NOW + 600)
        else:
            phone.revoke()
        return response_box(KEY, ID, DECISION)

    relay.answer = delayed
    with pytest.raises(accounts.Problem):
        phone.poll(ticket)


def test_rotation_invalidates_old_tickets_even_with_identical_key(ticket, relay):
    phone.revoke()
    pair_device(relay)
    relay.calls.clear()
    with pytest.raises(accounts.Problem):
        phone.publish(ticket)
    with pytest.raises(accounts.Problem):
        phone.poll(ticket)
    assert relay.calls == []


@pytest.mark.parametrize("status", [302, 404, 429, 503])
def test_retries_only_transient_failures(ticket, relay, status):
    relay.status = status
    with pytest.raises(accounts.Problem) as error:
        phone.publish(ticket)
    assert isinstance(error.value, phone.TemporaryError) == (status in {429, 503})
    phone.drop(ticket)  # Cleanup never masks the original failure.


def test_timeout_problem_does_not_echo_network_details(ticket, relay, monkeypatch):
    def timeout(connection):
        raise TimeoutError("private data")

    monkeypatch.setattr(HTTPSConnection, "getresponse", timeout)
    with pytest.raises(phone.TemporaryError) as error:
        phone.publish(ticket)
    assert "private data" not in str(error.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "pair"},
        {"digest": "invalid"},
        {"expires": NOW},
        {"expires": NOW + 601},
        {"text": "a" * (4 * 1024 * 1024)},
    ],
)
def test_invalid_review_cannot_be_issued(relay, changes):
    device = pair_device(relay)
    with pytest.raises(accounts.Problem):
        phone.make_ticket(device, ID, {**PREVIEW, **changes})
