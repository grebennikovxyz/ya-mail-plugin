from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage

import pytest
from imapclient.response_types import BodyData
from ya_mail import accounts, folders, mail, server


def insert(env, key, parent=None, folder="INBOX", text="Спасибо!", **headers):
    a, b = env
    sent = folder == "Sent"
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"] = ("person@example.org", a.email)[:: -1 if sent else 1]
    msg["Date"] = datetime.now(UTC) - timedelta(days=30 - key)
    msg["Subject"] = f"Заказ {key}"
    msg["Message-ID"] = f"<m{key}@example.org>"
    if parent is not None:
        msg["In-Reply-To"] = f"<m{parent}@example.org>"
    for name, value in headers.items():
        msg[name] = value
    msg.set_content(text)
    b.data.setdefault(folder, {})[key] = msg.as_bytes()
    return mail.Ref(account=a.email, folder=folder, validity=b.validity, uid=key)


def sent_role(box):
    box.list_folders = lambda: [
        ((rb"\Sent",) if f == "Sent" else (), b"/", f) for f in box.data
    ]


def test_compact_html_pages_preserve_flags_and_message_labels(env):
    _, box = env
    root = insert(env, 1)
    box.data["INBOX"][1] = (
        b"Content-Type: text/html\r\n\r\n<head>internal</head><p>Order</p>"
        b"<script>ignored</script><style>hidden</style><p>  approved  </p>"
    )
    box.permanent = ()
    server.modify_messages([root], mail.Changes(add_labels=["orders"]))
    box.flags[1] = {rb"\Flagged"}
    first = server.read_message(root, compact=True, count=5)
    tail = server.read_message(root, compact=True, offset=first["next_offset"])
    assert first["body_type"] == "text/plain" and first["truncated"]
    assert first["body"] + tail["body"] == "Order approved"
    assert tail["next_offset"] is None and not tail["truncated"]
    assert first["flags"] == [r"\Flagged"]
    assert first["labels"] == first["local_labels"] == ["orders"]
    assert server.read_message(root)["body_type"] == "text/html"
    assert box.flags[1] == {rb"\Flagged"}


def test_scope_transitive_sent_and_block(env):
    a, b = env
    sent_role(b)
    first = insert(env, 1)
    sent = insert(env, 2, 1, "Sent")
    last = insert(env, 3, 2)
    partial = server.read_thread(first)
    assert "Sent" in partial["excluded_folders"] and not partial["history_complete"]
    assert len(partial["messages"]) == 1
    full = server.read_threads([first, sent], include_sent=True, include_archive=True)
    for page in full["threads"]:
        assert [m["ref"]["uid"] for m in page["messages"]] == [1, 2, 3]
        assert page["history_complete"] and page["index_complete"]
        assert page["last_incoming"]["ref"] == last.model_dump()
        assert page["last_sent"]["ref"] == sent.model_dump()
    folders.update(a.email, "Sent", "/", "blocked", None)
    blocked = server.read_thread(first, include_sent=True)
    assert not blocked["history_complete"] and "Sent" in blocked["excluded_folders"]
    assert len(blocked["messages"]) == 1
    with pytest.raises(accounts.Problem):
        server.read_threads([first, sent], include_sent=True)


def test_mcp_preview_accepts_fifteen_roots_and_caps_the_batch(env):
    import asyncio
    import json

    from mcp.shared.memory import create_connected_server_and_client_session

    roots = [insert(env, i).model_dump() for i in range(1, 17)]

    async def exercise():
        async with create_connected_server_and_client_session(server.mcp) as session:
            preview = await session.call_tool("read_threads", {"refs": roots[:15]})
            assert not preview.isError
            assert len(json.loads(preview.content[0].text)["threads"]) == 15
            assert (await session.call_tool("read_threads", {"refs": roots})).isError

    asyncio.run(exercise())


def test_thread_pages_complete_and_stale_cursor(env, monkeypatch):
    _, b = env
    monkeypatch.setattr(mail, "THREAD_BATCH", 70)
    first = insert(env, 1)
    for i in range(2, 251):
        insert(env, i, i - 1, "INBOX" if i % 2 else "Orders")
    page = server.read_thread(first, limit=100)
    assert not page["index_complete"]
    for _ in range(3):
        if page["index_complete"]:
            break
        assert page["remaining_headers"] and page["next_after"] is None
        page = server.read_thread(first, limit=100)
    assert page["index_complete"]
    fetch = b.fetch
    fetched = []

    def trace(ids, items):
        if "FLAGS" in items:
            fetched.extend(ids)
        return fetch(ids, items)

    monkeypatch.setattr(b, "fetch", trace)
    found = []
    for _ in range(3):
        found.extend(m["ref"]["uid"] for m in page["messages"])
        if page["next_after"] is None:
            break
        cursor = mail.Ref(**page["next_after"])
        page = server.read_thread(first, limit=100, after=cursor)
    assert found == list(range(1, 251))
    assert len(fetched) <= 154
    assert not page["truncated"]
    with pytest.raises(accounts.Problem):
        server.read_thread(first, after=cursor.model_copy(update={"validity": 51}))


def test_index_progress_can_continue_without_rescanning_new_mail(env):
    a, b = env
    root = insert(env, 1)
    for i in range(2, 6):
        insert(env, i, i - 1)
    page = server.index_mail_headers(a.email, limit=3)
    assert page["examined"] == 3 and page["indexed"] == 3
    cursor = mail.Ref(**page["next_before"])
    b.calls.clear()
    rest = server.index_mail_headers(a.email, limit=3, before=cursor)
    assert rest["examined"] == 2 and rest["next_before"] is None
    assert b.calls[0][1][-1] == "1:2"
    assert server.read_thread(root)["index_complete"]
    b.validity += 1
    with pytest.raises(accounts.Problem):
        server.index_mail_headers(a.email, before=cursor)


def test_follow_up_uses_last_direction_not_seen(env):
    a, b = env
    sent_role(b)
    insert(env, 1)
    insert(env, 2, 1, "Sent")
    insert(env, 3, 2)
    insert(env, 4, folder="Sent")
    insert(env, 5, **{"List-Id": "<news.example.org>"})
    b.flags[3] = {rb"\Seen"}
    result = server.reply_digest(
        a.email, include_sent=True, include_archive=True, days=60
    )
    assert {i["ref"]["uid"]: i["action"] for i in result["items"]} == {
        3: "reply",
        4: "waiting",
    }
    assert result["history_complete"]
    no_sent = server.reply_digest(a.email, days=60)
    assert not no_sent["history_complete"] and all(
        i["action"] == "check" for i in no_sent["items"]
    )


def test_alias_reply_in_sent_marks_only_its_own_thread_as_uncertain(env):
    a, box = env
    sent_role(box)
    root = insert(env, 1)
    insert(env, 2, 1, "Sent")
    box.data["Sent"][2] = box.data["Sent"][2].replace(
        a.email.encode(), b"alias@example.org"
    )
    insert(env, 3)
    full = {"include_sent": True, "include_archive": True}
    digest = server.reply_digest(a.email, **full)
    assert not digest["history_complete"]
    assert {item["ref"]["uid"]: item["action"] for item in digest["items"]} == {
        1: "check",
        3: "reply",
    }
    assert not server.read_thread(root, **full)["history_complete"]


def test_digest_exclusions_and_revoked_sent_rights(env, monkeypatch):
    a, b = env
    sent_role(b)
    insert(env, 1)
    insert(env, 2, 1, "Sent")
    insert(env, 3, 2, "Archive")
    partial = server.reply_digest(a.email, include_sent=True)
    assert partial["scope_complete"] and not partial["history_complete"]
    assert (
        "Archive" in partial["excluded_folders"]
        and partial["items"][0]["action"] == "check"
    )
    full = server.reply_digest(a.email, include_sent=True, include_archive=True)
    assert full["items"][0]["action"] == "reply" and full["items"][0]["ref"]["uid"] == 3
    fetch = b.fetch

    def blocked(ids, items):
        if b.selected == "Sent":
            folders.update(a.email, "Sent", "/", "blocked", None)
        return fetch(ids, items)

    monkeypatch.setattr(b, "fetch", blocked)
    with pytest.raises(accounts.Problem):
        server.reply_digest(a.email, include_sent=True)


def test_conflicting_sent_role_never_yields_style_examples(env):
    a, b = env
    insert(env, 1, folder="Sent")
    b.list_folders = lambda: [
        ((rb"\Sent", rb"\Trash") if f == "Sent" else (), b"/", f) for f in b.data
    ]
    with pytest.raises(accounts.Problem):
        server.writing_examples(a.email, include_sent=True)
    assert not b.calls


def test_style_needs_consent_and_removes_quotes_automatic_mail_and_signatures(env):
    a, b = env
    sent_role(b)
    insert(env, 1, folder="Sent", text="Хорошо.\n-- \nСекрет подписи\n> Цитата")
    insert(env, 2, folder="Sent", text="Понял.\nВчера адресат написал:\nТекст цитаты")
    insert(env, 3, folder="Sent", **{"Auto-Submitted": "auto-replied"})
    insert(env, 4, folder="Sent", text="----- Forwarded message -----\nСекрет")
    with pytest.raises(accounts.Problem):
        server.writing_examples(a.email)
    assert not b.calls
    result = server.writing_examples(a.email, include_sent=True)
    assert {m["text"] for m in result["examples"]} == {"Хорошо.", "Понял."}
    assert not b.flags
    folders.update(a.email, "Sent", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        server.writing_examples(a.email, include_sent=True)


def test_style_rules_are_local_editable_and_deleted_with_account(env):
    a, b = env
    assert server.writing_style(a.email)["rules"] is None
    server.writing_style(a.email, "  Коротко.  ")
    assert server.writing_style(a.email)["rules"] == "Коротко."
    assert server.writing_style(a.email, "")["rules"] is None
    server.writing_style(a.email, "Вежливо.")
    accounts.forget(a.email)
    accounts.save(a)
    assert server.writing_style(a.email)["rules"] is None
    assert not b.calls


def test_light_search_and_attachment_content_type_match_same_part(env, monkeypatch):
    a, box = env
    box.add()
    box.data["INBOX"][90000] = box.data["INBOX"][1]
    page = server.search_message_ids(a.email, mail.Filter(), limit=1)
    assert page["refs"][0]["uid"] == 90000
    assert all(c[0] == "search" and "UID" in c[1] for c in box.calls)
    assert (
        server.search_message_ids(
            a.email, mail.Filter(), before=mail.Ref(**page["next_before"])
        )["refs"][0]["uid"]
        == 1
    )

    def structure(ids, items):
        assert items == ["BODYSTRUCTURE"]
        pdf = (
            b"APPLICATION",
            b"PDF",
            None,
            None,
            None,
            b"BASE64",
            10,
            None,
            (b"ATTACHMENT", (b"FILENAME*", b"utf-8''%D0%A1%D1%87%D1%91%D1%82.pdf")),
        )
        text = (b"TEXT", b"PLAIN", (b"NAME", b"readme.txt"), None, None, b"7BIT", 5, 1)
        return {
            i: {
                b"BODYSTRUCTURE": BodyData.create(
                    (text, pdf, b"MIXED") if i == 1 else text
                )
            }
            for i in ids
        }

    monkeypatch.setattr(box, "fetch", structure)
    filters = mail.Filter(attachment_name="счёт", attachment_type="application/pdf")
    assert [r["uid"] for r in server.search_message_ids(a.email, filters)["refs"]] == [
        1
    ]
    assert not server.search_message_ids(
        a.email, mail.Filter(attachment_name="txt", attachment_type="application/pdf")
    )["refs"]


def test_archive_search_requires_opt_in_and_respects_block(env):
    account, _ = env
    first = insert(env, 1)
    archived = insert(env, 2, 1, "Archive")
    only = server.search_message_ids(account.email, mail.Filter())
    assert only["refs"] == [first.model_dump()]
    page = server.search_messages(
        account.email, mail.Filter(), limit=1, include_archive=True
    )
    rest = server.search_message_ids(
        account.email,
        mail.Filter(),
        before=mail.Ref(**page["next_before"]),
        include_archive=True,
    )
    assert rest["refs"] == [archived.model_dump()]
    folders.update(account.email, "Archive", "/", "blocked", None)
    assert (
        server.search_message_ids(account.email, mail.Filter(), include_archive=True)
        == only
    )


def test_preindex_omitted_header_is_not_counted_or_skipped(env, monkeypatch):
    account, box = env
    insert(env, 1)
    insert(env, 2)
    fetch = box.fetch
    monkeypatch.setattr(box, "fetch", lambda ids, fields: {})
    page = server.index_mail_headers(account.email, limit=1)
    assert page["indexed"] == 0 and page["missing"] == 1
    assert page["next_before"] is None
    monkeypatch.setattr(box, "fetch", fetch)
    assert server.index_mail_headers(account.email)["indexed"] == 2


def test_batch_separates_mailboxes_and_unrequested_archives(env):
    account, _ = env
    first = insert(env, 1)
    archive = insert(env, 2, 1, "Archive")
    other = first.model_copy(update={"account": "other@example.org"})
    with pytest.raises(accounts.Problem):
        server.read_threads([first, other])
    normal, explicit = server.read_threads([first, archive])["threads"]
    assert [m["ref"] for m in normal["messages"]] == [first.model_dump()]
    assert [m["ref"] for m in explicit["messages"]] == [
        first.model_dump(),
        archive.model_dump(),
    ]
    assert (
        server.read_thread(first, include_archive=True)["messages"]
        == explicit["messages"]
    )
    with pytest.raises(accounts.Problem):
        server.index_mail_headers(account.email, before=other)


def test_thread_labels_do_not_spread_to_duplicate_ids_or_other_accounts(env):
    account, box = env
    first = insert(env, 1)
    box.data["INBOX"][2] = box.data["INBOX"][1]
    box.permanent = ()
    server.modify_messages([first], mail.Changes(add_labels=["orders"]))
    page = server.read_thread(first)
    assert [m["local_labels"] for m in page["messages"]] == [["orders"], []]
    other = accounts.Account("other@example.org", "read", "fake")
    accounts.save(other)
    another = server.read_thread(first.model_copy(update={"account": other.email}))
    assert not any(m["labels"] for m in another["messages"])
    server.writing_style(account.email, "Лаконично")
    assert server.writing_style(other.email)["rules"] is None


def test_header_only_tools_do_not_learn_or_fetch_bodies(env):
    account, box = env
    sent_role(box)
    root = insert(env, 1)
    insert(env, 2, 1, "Sent")
    server.index_mail_headers(account.email)
    server.read_threads([root], include_sent=True)
    server.reply_digest(account.email, include_sent=True)
    assert not any(c[0] == "fetch" and "BODY.PEEK[]" in c[1] for c in box.calls)
    with accounts.database() as db:
        assert db.execute("SELECT count(*) FROM observed_uids").fetchone()[0] == 0
    server.writing_examples(account.email, include_sent=True)
    with accounts.database() as db:
        assert db.execute("SELECT count(*) FROM observed_uids").fetchone()[0] == 0


def test_thread_cannot_use_replaced_connection(env, monkeypatch):
    account, box = env
    root = insert(env, 1)
    fetch = box.fetch

    def reconnect(ids, fields):
        accounts.save(account)
        return fetch(ids, fields)

    monkeypatch.setattr(box, "fetch", reconnect)
    with pytest.raises(accounts.Problem):
        server.read_thread(root)
    with accounts.database() as db:
        assert not db.execute("SELECT uid FROM thread_headers").fetchall()


def test_nonselectable_sent_folder_is_not_a_style_source(env):
    account, box = env
    insert(env, 1, folder="Sent")
    box.list_folders = lambda: [((rb"\Sent", rb"\Noselect"), b"/", "Sent")]
    with pytest.raises(accounts.Problem):
        server.writing_examples(account.email, include_sent=True)
    assert not box.calls


def test_digest_merges_all_reference_fields(env):
    account, box = env
    sent_role(box)
    insert(env, 1)
    insert(env, 2, folder="Sent", References="<unrelated@example.org>")
    box.data["Sent"][2] = box.data["Sent"][2].replace(
        b"References:",
        b"References: <another@example.org>\r\nReferences: <m1@example.org>\r\nReferences:",
    )
    result = server.reply_digest(account.email, include_sent=True, include_archive=True)
    assert [item["action"] for item in result["items"]] == ["waiting"]
