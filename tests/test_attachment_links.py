import socket
import time
from email.message import EmailMessage
from http.client import HTTPConnection
from urllib.parse import quote, urlsplit

import pytest
from ya_mail import accounts, attachment_links, folders, mail, server


@pytest.fixture
def inbox(env, monkeypatch):
    acc, box = env
    monkeypatch.setattr(attachment_links, "mailbox", server.mailbox)
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
    return acc, box, ref


def request(url, *, method="GET", host=None, suffix=""):
    conn = HTTPConnection(url.hostname, url.port, timeout=2)
    try:
        headers = {"Host": host} if host else {}
        conn.request(method, url.path + suffix, headers=headers)
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


def assert_closed(url):
    with (
        pytest.raises(OSError),
        socket.create_connection((url.hostname, url.port), timeout=0.3),
    ):
        pytest.fail("The link still accepts connections")


def test_deleted_before_expunge_is_not_downloadable(inbox):
    _, box, ref = inbox
    link = attachment_links.create_attachment_link(ref, 1)
    box.flags[ref.uid] = {rb"\Deleted"}
    assert request(urlsplit(link["url"]))[0] == 404


def test_only_one_local_download_no_logs_no_body_in_url(inbox, capsys):
    acc, box, ref = inbox
    link = attachment_links.create_attachment_link(ref, 1)
    url = urlsplit(link["url"])
    assert url.scheme == "http" and url.hostname == "127.0.0.1"
    assert url.port and not url.query and not url.fragment
    assert len(url.path) >= 43 and "fixture" not in str(link)
    assert acc.email not in str(link) and acc.password not in str(link)
    assert 0 < link["expires_in_seconds"] <= 120
    assert link["name"] == "Счёт.pdf" and link["size"] == 7
    assert link["single_use"] and link["local_only"]

    for options in (
        {"suffix": "x"},
        {"suffix": "?redirect=x"},
        {"host": "test.invalid"},
        {"method": "HEAD"},
        {"method": "POST"},
    ):
        status, headers, data = request(url, **options)
        assert 400 <= status < 500 and "Location" not in headers
        assert b"fixture" not in data

    status, headers, data = request(url)
    assert status == 200 and data == b"fixture"
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "no-store" in headers["Cache-Control"]
    assert headers["Content-Disposition"].startswith("attachment;")
    assert "filename*=UTF-8''" + quote("Счёт.pdf") in headers["Content-Disposition"]
    assert "Access-Control-Allow-Origin" not in headers
    assert_closed(url)
    assert not box.writable and box.calls.count(("fetch", ("BODY.PEEK[]",))) == 1
    assert capsys.readouterr() == ("", "")


def test_only_selected_part_with_safe_filename(inbox):
    _, box, ref = inbox
    msg = EmailMessage()
    msg.set_content("Private body")
    msg.add_attachment(b"omit", maintype="text", subtype="plain", filename="other.txt")
    msg.add_attachment(
        b"<html>payload</html>",
        maintype="text",
        subtype="html",
        filename='../..\\folder/a"\u202e.html',
    )
    box.data["INBOX"][1] = msg.as_bytes()
    with pytest.raises(accounts.Problem):
        attachment_links.create_attachment_link(ref, 3)
    link = attachment_links.create_attachment_link(ref, 2)
    status, headers, data = request(urlsplit(link["url"]))
    assert status == 200 and data == b"<html>payload</html>"
    assert link["name"] == "a__.html"
    assert "filename*=UTF-8''a__.html" in headers["Content-Disposition"]


@pytest.mark.parametrize(
    "action", ["block", "reconnect", "forget", "uidvalidity", "delete"]
)
def test_recheck_permissions_and_message_on_download(inbox, action):
    acc, box, ref = inbox
    url = urlsplit(attachment_links.create_attachment_link(ref, 1)["url"])
    if action == "block":
        folders.update(acc.email, ref.folder, "/", "blocked", None)
    elif action == "reconnect":
        accounts.save(acc)
    elif action == "forget":
        accounts.forget(acc.email)
    elif action == "uidvalidity":
        box.validity += 1
    elif action == "delete":
        box.data[ref.folder].clear()
    status, _, body = request(url)
    assert 400 <= status < 500 and not body
    assert_closed(url)


def test_denied_or_changed_while_issuing_link(inbox, monkeypatch):
    acc, box, ref = inbox
    original = box.fetch

    def reconnect(*args):
        result = original(*args)
        accounts.save(acc)
        return result

    monkeypatch.setattr(box, "fetch", reconnect)
    with pytest.raises(accounts.Problem):
        attachment_links.create_attachment_link(ref, 1)
    monkeypatch.setattr(box, "fetch", original)
    folders.update(acc.email, ref.folder, "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        attachment_links.create_attachment_link(ref, 1)


def test_switched_profile_is_rejected_before_opening_its_database(inbox, monkeypatch):
    _, _, ref = inbox
    url = urlsplit(attachment_links.create_attachment_link(ref, 1)["url"])
    other = accounts.DATA / "other"
    monkeypatch.setattr(accounts, "DATA", other)
    status, _, data = request(url)
    assert status == 404 and not data
    assert not other.exists()


def test_connection_change_during_final_message_check_revokes_link(inbox, monkeypatch):
    acc, box, ref = inbox
    url = urlsplit(attachment_links.create_attachment_link(ref, 1)["url"])
    flags = box.get_flags

    def reconnect(uids):
        result = flags(uids)
        accounts.save(acc)
        return result

    monkeypatch.setattr(box, "get_flags", reconnect)
    status, _, data = request(url)
    assert status == 404 and not data


def test_bounded_links_expire_even_with_incomplete_headers(inbox, monkeypatch):
    _, _, ref = inbox
    monkeypatch.setattr(attachment_links, "_ttl", 0.6)
    urls = [
        urlsplit(attachment_links.create_attachment_link(ref, 1)["url"])
        for _ in range(4)
    ]
    assert len({url.path for url in urls}) == 4
    with pytest.raises(accounts.Problem):
        attachment_links.create_attachment_link(ref, 1)
    with socket.create_connection(
        (urls[-1].hostname, urls[-1].port), timeout=1
    ) as slow:
        slow.sendall(f"GET {urls[-1].path} HTTP/1.1\r\n".encode())
        time.sleep(0.8)
        try:
            assert not slow.recv(1024)
        except ConnectionResetError:
            pass
    assert_closed(urls[0])
    assert_closed(urls[-1])
    assert (
        request(urlsplit(attachment_links.create_attachment_link(ref, 1)["url"]))[2]
        == b"fixture"
    )
