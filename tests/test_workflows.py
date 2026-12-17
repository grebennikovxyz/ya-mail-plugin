"""Regression tests for mailbox-local references and bounded workflows."""

import asyncio
import base64
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from ya_mail import accounts, folders, mail, removal, server


def ref(acc, uid=1, folder="INBOX"):
    return mail.Ref(account=acc.email, folder=folder, uid=uid, validity=50)


def test_id_search_no_fetch_or_learning_and_senders(env):
    a, b = env
    b.add()
    b.add()
    b.data["Clients"] = {}
    b.add("Clients")
    accounts.save(accounts.Account("read@example.org", "read", "fixture"))
    senders = server.list_sending_addresses()
    assert [s["email"] for s in senders["addresses"]] == [a.email]
    page = server.search_message_ids(a.email, mail.Filter(), limit=2)
    assert server.search_email_ids(a.email, mail.Filter(), limit=2) == {
        **page,
        "count": 2,
    }
    assert page["refs"] == [ref(a, 2).model_dump(), ref(a).model_dump()]
    tail = server.search_message_ids(
        a.email, mail.Filter(), before=mail.Ref(**page["next_before"])
    )
    assert tail == {"refs": [ref(a, 1, "Clients").model_dump()], "next_before": None}
    assert not any(c[0] == "fetch" for c in b.calls)


def test_incomplete_headers_are_retried(env, monkeypatch):
    a, b = env
    b.add()
    fetch = b.fetch

    def partial(ids, items):
        if "MESSAGE-ID IN-REPLY-TO" in items[0]:
            return {}
        return fetch(ids, items)

    monkeypatch.setattr(b, "fetch", partial)
    assert not server.read_thread(ref(a))["index_complete"]
    monkeypatch.setattr(b, "fetch", fetch)
    assert (
        server.count_messages(a.email, mail.Filter(message_id="1-INBOX@example.org"))[
            "total"
        ]
        == 1
    )
    assert server.read_thread(ref(a))["messages"][0]["ref"] == ref(a).model_dump()


def test_thread_pages_and_batch_respect_sent_and_blocks(env, monkeypatch):
    a, b = env
    b.add()
    b.data["Sent"] = {}
    b.add("Sent")
    b.data["Sent"][1] = b.data["Sent"][1].replace(
        b"Message-ID:", b"In-Reply-To: <1-INBOX@example.org>\r\nMessage-ID:"
    )
    b.add()
    monkeypatch.setattr(
        b,
        "list_folders",
        lambda: [
            ((rb"\Sent",) if name == "Sent" else (), b"/", name) for name in b.data
        ],
    )
    assert len(server.read_thread(ref(a))["messages"]) == 1
    result = server.read_threads([ref(a), ref(a, 2)], include_sent=True, limit=1)
    page = result["threads"][0]
    assert page["truncated"] and len(result["threads"]) == 2
    cursor = mail.Ref(**page["next_after"])
    assert (
        server.read_thread(ref(a), include_sent=True, after=cursor)["messages"][0][
            "ref"
        ]["folder"]
        == "Sent"
    )
    with pytest.raises(accounts.Problem):
        server.read_thread(ref(a, 2), after=cursor)
    folders.update(a.email, "Sent", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        server.read_thread(ref(a), include_sent=True, after=cursor)


def test_local_labels_bound_to_uid_and_mapped_on_confirmed_move(env):
    a, b = env
    b.add()
    b.data["INBOX"][2] = b.data["INBOX"][1]
    b.permanent = ()
    server.modify_messages([ref(a)], mail.Changes(add_labels=["orders"]))

    def matching(folder):
        return [
            m["ref"]["uid"]
            for m in server.search_messages(
                a.email, mail.Filter(label="orders"), folder
            )["messages"]
        ]

    assert matching("INBOX") == [1]
    removal.record_move(a.email, "Archive", 1, b"[COPYUID 50 1 4]", [ref(a)])
    b.data["Archive"][4] = b.data["INBOX"].pop(1)
    assert matching("Archive") == [4] and not matching("INBOX")
    server.set_label_color(a.email, "orders", "#eaa110")
    assert server.list_labels(a.email)["local_colors"]["orders"] == "#eaa110"
    server.set_label_color(a.email, "orders", None)
    assert not server.list_labels(a.email)["local_colors"]


def test_download_pages_once_and_recheck_access(env):
    a, b = env
    b.add()
    chunks = [server.read_attachment(ref(a), 1, offset=i, count=3) for i in (0, 3, 6)]
    assert b"".join(base64.b64decode(c["base64"]) for c in chunks) == b"fixture"
    assert b.calls.count(("fetch", ("BODY.PEEK[]",))) == 1
    del b.data["INBOX"][1]
    with pytest.raises(accounts.Problem):
        server.read_attachment(ref(a), 1, offset=1)
    folders.update(a.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        server.read_attachment(ref(a), 1, offset=3)


def test_inline_image_does_not_become_an_order_file():
    m = EmailMessage()
    m.set_content("ok")
    m.add_related(b"icon", maintype="image", subtype="png", cid="<logo>")
    assert list(mail.parts(m)) == []
    m.add_attachment(b"file", maintype="image", subtype="png", filename="logo.png")
    assert [p.get_filename() for p in mail.parts(m)] == ["logo.png"]


def test_inline_logo_keeps_legacy_attachment_number_and_disk_path(env):
    a, b = env
    m = EmailMessage()
    m.set_content("ok")
    m.add_related(b"icon", maintype="image", subtype="png", cid="<logo>")
    m.add_attachment(
        b"print", maintype="application", subtype="pdf", filename="art.pdf"
    )
    b.data["INBOX"][1] = m.as_bytes()
    message = server.read_message(ref(a))
    assert [f["part"] for f in message["attachments"]] == [2]
    assert [f["part"] for f in message["inline_parts"]] == [1]
    assert base64.b64decode(server.read_attachment(ref(a), 2)["base64"]) == b"print"
    assert base64.b64decode(server.read_attachment(ref(a), 1)["base64"]) == b"icon"
    files = server.route_attachments(ref(a), "owner", "/Orders", [])["files"]
    assert len(files) == 1 and files[0]["path"].endswith("-2-art.pdf")
    all_files = server.route_attachments(
        ref(a), "owner", "/Orders", [], include_inline=True
    )["files"]
    assert [item["part"] for item in all_files] == [1, 2]


def approve(yes=True):
    return SimpleNamespace(
        elicit=AsyncMock(
            return_value=SimpleNamespace(
                action="accept", data=SimpleNamespace(apply_labels=yes)
            )
        )
    )


def test_single_label_uses_frozen_uids_and_approval(env):
    a, b = env
    b.add()
    b.add()
    b.permanent = ()
    server.modify_messages([ref(a)], mail.Changes(add_labels=["orders"]))
    draft = server.preview_label(a.email, mail.Filter(), "orders")
    job = UUID(draft["job_id"])
    assert draft["total"] == len(draft["examples"]) == 2
    b.add()
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_label(a.email, job, approve(False)))
    assert server.label_status(a.email, job)["remaining"] == 2
    state = asyncio.run(server.apply_label(a.email, job, approve()))
    assert state["counts"] == {"added": 1, "existing": 1}
    assert state["job_id"] == str(job) and state["remaining"] == 0
    assert server.count_messages(a.email, mail.Filter(label="orders"))["total"] == 2
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_label(a.email, job, approve(False), undo=True))
    undone = asyncio.run(server.apply_label(a.email, job, approve(), undo=True))
    assert undone["undo"] and undone["counts"]["undone"] == 1
    assert server.search_email_ids(a.email, mail.Filter(label="orders"))["refs"] == [
        ref(a).model_dump()
    ]
    folders.update(a.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        server.label_status(a.email, job)


def test_lost_single_label_response_counts_each_uid_once(env, monkeypatch):
    a, b = env
    b.add()
    job = UUID(server.preview_label(a.email, mail.Filter(), "x")["job_id"])
    original = b.add_flags

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("lost")

    monkeypatch.setattr(b, "add_flags", lost)
    with pytest.raises(OSError):
        asyncio.run(server.apply_label(a.email, job, approve()))
    assert server.label_status(a.email, job)["counts"] == {"uncertain": 1}
    stopped = asyncio.run(server.apply_label(a.email, job, approve(), undo=True))
    assert stopped["counts"] == {"uncertain": 1} and b"x" in b.flags[1]


def test_label_exceptions_follow_uid_and_ignore_unrelated_plans(env):
    a, b = env
    b.add()
    b.data["INBOX"].update(dict.fromkeys(range(2, 103), b.data["INBOX"][1]))
    multiple = server.preview_bulk_labels(a.email, mail.Filter(), ["first", "second"])
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_label(a.email, UUID(multiple["plan_id"]), approve()))
    job = UUID(server.preview_label(a.email, mail.Filter(), "tag")["job_id"])
    b.data["INBOX"].clear()
    for _ in range(2):
        state = asyncio.run(server.apply_label(a.email, job, approve()))
    assert state["counts"] == {"missing": 102}
    assert state["next_after_uid"] == 100
    page = server.label_status(a.email, job, state["next_after_uid"])
    assert [x["uid"] for x in page["exceptions"]] == [101, 102]
    assert page["next_after_uid"] is None
    empty = server.preview_label(a.email, mail.Filter(), "tag")
    assert server.label_status(a.email, UUID(empty["job_id"]))["remaining"] == 0


def test_bulk_frozen_across_three_folders_and_retry(env):
    a, b = env
    b.permanent = ()
    for folder, n in [("INBOX", 105), ("Clients", 100), ("Other", 45)]:
        b.data[folder] = {}
        b.add(folder)
        for uid in range(2, n + 1):
            b.data[folder][uid] = b.data[folder][1]
    plan = server.preview_bulk_labels(a.email, mail.Filter(), ["orders"])
    assert plan["total"] == 250 and len(plan["folders"]) == 3 and not b.flags
    b.add()
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], approve(False)))
    ctx = approve()
    for _ in range(6):
        state = asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], ctx))
        if state["done"]:
            break
    assert state["done"] and state["applied"] == 250
    assert ctx.elicit.await_count == 1
    assert asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], ctx)) == state
    assert server.count_messages(a.email, mail.Filter(label="orders"))["total"] == 105
    assert not server.search_messages(a.email, mail.Filter(), "INBOX", 1)["messages"][
        0
    ]["labels"]


def test_bulk_rechecks_permissions_and_missing_messages(env):
    a, b = env
    b.add()
    plan = server.preview_bulk_labels(a.email, mail.Filter(), ["orders"])
    del b.data["INBOX"][1]
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], approve()))
    folders.update(a.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], approve()))
    assert not b.flags


def test_legacy_tags_need_explicit_reassignment_and_never_drive_filters(env):
    a, b = env
    b.add()
    b.permanent = ()
    legacy = mail.header_hash("<1-INBOX@example.org>")
    with accounts.database() as db:
        db.execute("INSERT INTO local_tags VALUES(?,?,?)", (a.email, "orders", legacy))
    row = server.search_messages(a.email, mail.Filter())["messages"][0]
    assert "orders" in row["unverified_local_labels"] and not row["labels"]
    assert not server.search_message_ids(a.email, mail.Filter(label="orders"))["refs"]
    server.modify_messages([ref(a)], mail.Changes(add_labels=["orders"]))
    row = server.search_messages(a.email, mail.Filter())["messages"][0]
    assert "orders" in row["local_labels"] and not row["unverified_local_labels"]


def test_bulk_pause_after_partial_completion_and_changed_rights(env):
    a, b = env
    b.permanent = ()
    b.add()
    b.data["Next"] = {}
    b.add("Next")
    plan = server.preview_bulk_labels(a.email, mail.Filter(), ["ready"])
    ctx = approve()
    state = asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], ctx))
    assert state["applied"] == 1 and not state["done"]
    folders.update(a.email, "Next", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], ctx))
    with accounts.database() as db:
        assert db.execute("SELECT position FROM label_plans").fetchone()[0] == 1
    folders.update(a.email, "Next", "/", "normal", "blocked")
    assert asyncio.run(server.apply_bulk_labels(a.email, plan["plan_id"], ctx))["done"]
    assert ctx.elicit.await_count == 1


def test_cache_releases_timers_when_finished(env, monkeypatch):
    from unittest.mock import MagicMock

    from ya_mail import downloads

    timer = MagicMock()
    monkeypatch.setattr(downloads, "Timer", timer)
    a, b = env
    b.add()
    server.read_attachment(ref(a), 1, count=2)
    server.read_attachment(ref(a), 1, offset=2)
    timer.return_value.cancel.assert_called_once()
