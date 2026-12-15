from contextlib import nullcontext
from email import policy
from email.message import EmailMessage
from unittest.mock import Mock

import pytest
from ya_mail import accounts, folders, server


def put(box, folder, recipient, cc=None):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "client@example.org"
    msg["To"] = recipient
    if cc:
        msg["Cc"] = cc
    msg["Message-ID"] = "<copy@example.org>"
    msg.set_content("private")
    box.data[folder][len(box.data[folder]) + 1] = msg.as_bytes()


def test_one_hub_one_session_and_catalog(env, monkeypatch):
    acc, box = env
    with pytest.raises(accounts.Problem):
        server.collector_overview(acc.email)
    for i in range(10):
        source = f"source{i}@example.org"
        accounts.save(accounts.Account(source, "send", "fixture"))
        folder = f"Shop/{i}"
        box.data[folder] = {}
        server.set_collector(acc.email, folder, source)
        put(box, folder, source)
    connect = Mock(return_value=nullcontext(box))
    monkeypatch.setattr(server, "mailbox", connect)
    monkeypatch.setattr(box, "list_folders", Mock(wraps=box.list_folders))
    rows = server.collector_overview(acc.email)["folders"]
    assert connect.call_count == box.list_folders.call_count == 1
    assert connect.call_args.args[0].email == acc.email and len(rows) == 10
    assert {row["source"] for row in rows} == {
        f"source{i}@example.org" for i in range(10)
    }
    for row in rows:
        item = row["messages"][0]
        assert (
            item["ref"]["account"] == acc.email
            and item["ref"]["folder"] == row["folder"]
        )
        assert item["recipient_match"] and not item["can_reply"]
    assert all("BODY.PEEK[]" not in args[1] for args in box.calls if args[0] == "fetch")
    box.calls.clear()
    server.poll_collector(acc.email, "qa")
    server.poll_collector(acc.email, "qa")
    assert not box.calls
    put(box, "Shop/4", "source4@example.org")
    connect.reset_mock()
    box.list_folders.reset_mock()
    batch = server.poll_collector(acc.email, "qa")["folders"][4]
    assert connect.call_count == box.list_folders.call_count == 1
    assert [a[0] for a in box.calls] == ["search", "fetch"]
    assert (
        server.poll_collector(acc.email, "qa")["folders"][4]["receipt"]
        == batch["receipt"]
    )
    assert server.acknowledge_batch(acc.email, "qa", batch["receipt"], "Shop/4")[
        "advanced"
    ]


def test_excluded_missing_or_recreated(env, monkeypatch):
    acc, box = env
    for name in ("Skip", "Private/One", "Orders", "Gone", "Old", "A"):
        box.data[name] = {}
        server.set_collector(acc.email, name, "shop@gmail.com")
    box.data["Private"] = {}
    del box.data["Gone"]
    for folder, mode in [
        ("Skip", "skip"),
        ("Private", "blocked"),
        ("Orders", "priority"),
    ]:
        folders.update(acc.email, folder, "/", mode, None)
    select = box.select_folder

    def replaced(name, readonly=False):
        assert name not in {"Skip", "Private/One"}
        result = select(name, readonly)
        if name == "Old":
            result[b"UIDVALIDITY"] += 1
        return result

    monkeypatch.setattr(box, "select_folder", replaced)
    for group in (
        server.collector_overview(acc.email),
        server.poll_collector(acc.email, "qa"),
    ):
        assert group["excluded"] == ["Gone", "Private/One", "Skip"]
        assert [i["folder"] for i in group["folders"]] == ["Orders", "A", "Old"]
        assert "error" in group["folders"][-1]
    with accounts.database() as db:
        assert not db.execute("SELECT 1 FROM feeds WHERE folder='Old'").fetchone()


def test_match_uses_visible_recipients_not_folder_name(env):
    acc, box = env
    for folder, source in [("First", "one@example.org"), ("Second", "two@example.org")]:
        box.data[folder] = {}
        accounts.save(accounts.Account(source, "send", "fixture"))
        server.set_collector(acc.email, folder, source, source)
    put(box, "First", "undisclosed-recipients:;")
    put(box, "First", "other@example.org")
    put(box, "First", "one@example.org", "two@example.org")
    put(box, "First", "client@example.org", "One <ONE@EXAMPLE.ORG>")
    rows = server.collector_overview(acc.email)["folders"][0]["messages"]
    assert [m["can_reply"] for m in rows] == [True, False, False, False]
    assert [m["recipient_match"] for m in rows] == [True, False, False, False]


def test_block_while_reading_never_returns_headers(env, monkeypatch):
    acc, box = env
    box.data["Shop"] = {}
    server.set_collector(acc.email, "Shop", "one@example.org")
    put(box, "Shop", "one@example.org")
    fetch = box.fetch

    def revoke(*args):
        folders.update(acc.email, "Shop", "/", "blocked", None)
        return fetch(*args)

    monkeypatch.setattr(box, "fetch", revoke)
    result = server.collector_overview(acc.email)
    assert "messages" not in str(result) and "error" in str(result)


@pytest.mark.parametrize("manual", [True, False])
def test_exclude_during_search_does_not_reserve_or_fetch(env, monkeypatch, manual):
    acc, box = env
    box.data["Shop"] = {}
    server.set_collector(acc.email, "Shop", "shop@gmail.com")
    put(box, "Shop", "shop@gmail.com")
    search = box.search

    def block(*args, **kwargs):
        folders.update(acc.email, "Shop", "/", "blocked", None)
        return search(*args, **kwargs)

    monkeypatch.setattr(box, "search", block)
    result = (
        server.collector_overview(acc.email)
        if manual
        else server.poll_collector(acc.email, "qa", include_existing=True)
    )
    assert "error" in str(result)
    with accounts.database() as db:
        assert not db.execute(
            "SELECT receipt FROM feeds WHERE receipt IS NOT NULL"
        ).fetchone()
        assert not db.execute("SELECT 1 FROM feed_batches").fetchone()
    assert not any(call[0] == "fetch" for call in box.calls)


@pytest.mark.parametrize("manual", [True, False])
def test_refused_folder_does_not_break_other_folders(env, monkeypatch, manual):
    from imaplib import IMAP4

    acc, box = env
    for folder in ["One", "Two"]:
        box.data[folder] = {}
        server.set_collector(acc.email, folder, "shop@gmail.com")
        put(box, folder, "shop@gmail.com")
    select = box.select_folder

    def missing(name, readonly=False):
        if name == "One":
            raise IMAP4.error("sensitive example")
        return select(name, readonly)

    monkeypatch.setattr(box, "select_folder", missing)
    result = (
        server.collector_overview(acc.email)
        if manual
        else server.poll_collector(acc.email, "qa", include_existing=True)
    )
    failed, ok = result["folders"]
    assert "error" in failed and "sensitive" not in str(failed)
    assert ok["messages"][0]["ref"]["folder"] == "Two"


def test_memory_export_keeps_one_list_per_scan(env, monkeypatch):
    acc, box = env
    for name in ["One", "Two"]:
        box.data[name] = {}
        server.set_collector(acc.email, name, "shop@gmail.com")
        put(box, name, "shop@gmail.com")
    with accounts.database() as db:
        db.execute("INSERT INTO memory_exports VALUES(?)", (acc.email,))
    monkeypatch.setattr(box, "list_folders", Mock(wraps=box.list_folders))
    assert len(server.collector_overview(acc.email)["folders"]) == 2
    assert box.list_folders.call_count == 1
    assert len(list(accounts.DATA.rglob("mail-memory.md"))) == 1
