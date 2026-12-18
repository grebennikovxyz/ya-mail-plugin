from datetime import date
from email import policy
from email.message import EmailMessage

import pytest
from imapclient.response_types import BodyData
from ya_mail import accounts, folders, knowledge, mail, message_tools, server


@pytest.fixture
def metadata_env(env, monkeypatch):
    acc, box = env
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
    text = (b"TEXT", b"PLAIN", None, None, None, b"7BIT", 25, 2)
    logo = (b"IMAGE", b"PNG", None, b"<logo>", None, b"BASE64", 31)
    pdf = (
        b"APPLICATION",
        b"PDF",
        None,
        None,
        None,
        b"BASE64",
        890,
        None,
        (b"ATTACHMENT", (b"FILENAME*", b"utf-8''%D0%A1%D1%87%D1%91%D1%82.pdf")),
    )
    structure = BodyData.create(((text, logo, b"RELATED"), pdf, b"MIXED"))
    original_fetch = box.fetch

    def fetch(ids, items):
        assert not box.writable
        assert set(items) <= {mail.HEADER_PEEK, "BODYSTRUCTURE", "RFC822.SIZE", "FLAGS"}
        rows = original_fetch(ids, items)
        for row in rows.values():
            del row[b"BODY[]"]
            row[b"RFC822.SIZE"] = mail.MAX_MESSAGE + 1
            if "BODYSTRUCTURE" in items:
                row[b"BODYSTRUCTURE"] = structure
        return rows

    monkeypatch.setattr(box, "fetch", fetch)
    for name in ("remember_read", "refresh_export", "observe"):
        monkeypatch.setattr(
            knowledge, name, lambda *args: pytest.fail("contact learning")
        )
    return acc, box, ref


def test_metadata_skips_body_limit_and_counts_inline_part_numbers(metadata_env):
    acc, box, ref = metadata_env
    result = mail.read(box, acc, ref, 0, 20, format="metadata")
    assert result["headers"]["Subject"] == "Счёт за печать"
    assert result["bytes"] == mail.MAX_MESSAGE + 1
    assert result["attachments"] == [
        {"part": 2, "name": "Счёт.pdf", "type": "application/pdf", "bytes": 890}
    ]
    assert result["inline_parts"] == [
        {"part": 1, "name": None, "type": "image/png", "bytes": 31}
    ]
    assert "body" not in result and not box.flags
    assert len(box.calls) == 1
    assert message_tools.get_message(ref) == result


def test_watch_event_returns_attachment_inventory_without_body(
    metadata_env, monkeypatch
):
    from ya_mail import watch, watch_codex

    acc, box, _ = metadata_env
    watch.configure(acc.email, "INBOX", watch.Rule(mode="urgent"))
    box.add()
    monkeypatch.setattr(watch_codex, "ready", lambda rule: True)
    reports = []

    def analyze(event_id, *args):
        reports.extend(watch.event_data(event_id, metadata=True))
        return "report"

    monkeypatch.setattr(watch_codex, "run", analyze)
    watch.tick()
    assert len(reports) == 1
    assert reports[0]["attachments"][0]["type"] == "application/pdf"
    assert "body" not in reports[0]


def test_metadata_refuses_stale_or_blocked_folder(metadata_env):
    acc, box, ref = metadata_env
    with pytest.raises(accounts.Problem):
        mail.read(
            box, acc, ref.model_copy(update={"validity": 51}), 0, 1, format="metadata"
        )
    folders.update(acc.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        mail.read(box, acc, ref, 0, 1, format="metadata")
    assert not box.calls


def test_label_page_batches_metadata_and_preserves_cursor(metadata_env):
    acc, box, ref = metadata_env
    for i in range(3):
        box.add(subject=str(i))
    box.flags = {uid: {b"work"} for uid in (1, 2, 4)}
    result = message_tools.list_messages_by_label(acc.email, "work", "INBOX", limit=2)
    assert result["count"] == 2
    assert [m["ref"]["uid"] for m in result["messages"]] == [4, 2]
    assert all(m["attachments"][0]["name"] == "Счёт.pdf" for m in result["messages"])
    assert sum(call[0] == "fetch" for call in box.calls) == 1
    page = message_tools.list_messages_by_label(
        acc.email, "work", "INBOX", before=mail.Ref(**result["next_before"])
    )
    assert page["messages"][0]["ref"] == ref.model_dump()
    assert page["next_before"] is None
    with accounts.database() as db:
        assert db.execute("SELECT count(*) FROM observed_uids").fetchone()[0] == 0


def test_list_folder_date_range_and_block(metadata_env):
    acc, box, ref = metadata_env
    start, end = date(2026, 3, 1), date(2026, 4, 1)
    result = message_tools.list_messages_in_folder(
        acc.email, "INBOX", since=start, until=end
    )
    assert result["messages"][0]["ref"] == ref.model_dump()
    assert box.calls[0][1] == ["UNDELETED", "SINCE", start, "BEFORE", end]
    with pytest.raises(accounts.Problem):
        message_tools.list_messages_in_folder(
            acc.email, "INBOX", since=end, until=start
        )
    folders.update(acc.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        message_tools.list_messages_in_folder(acc.email, "INBOX")


def test_local_label_selection_does_not_leak_to_other_folders(metadata_env):
    acc, box, ref = metadata_env
    box.permanent = ()
    box.data["Work"] = {1: box.data["INBOX"][1]}
    server.modify_messages([ref], mail.Changes(add_labels=["Заказы"]))
    page = message_tools.list_messages_by_label(acc.email, "Заказы")
    assert [m["ref"] for m in page["messages"]] == [ref.model_dump()]
    assert page["messages"][0]["local_labels"] == ["Заказы"]


def test_metadata_rechecks_folder_after_fetch(metadata_env, monkeypatch):
    acc, box, ref = metadata_env
    fetch = box.fetch

    def block(ids, items):
        rows = fetch(ids, items)
        folders.update(acc.email, "INBOX", "/", "blocked", None)
        return rows

    monkeypatch.setattr(box, "fetch", block)
    with pytest.raises(accounts.Problem):
        mail.read(box, acc, ref, 0, 100, format="metadata")


def test_metadata_does_not_treat_missing_mime_data_as_no_attachments(env):
    acc, box = env
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
    with pytest.raises(accounts.Problem, match="структуру"):
        mail.read(box, acc, ref, 0, 100, format="metadata")


@pytest.fixture
def alternative(env):
    acc, box = env
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=1)
    msg = EmailMessage(policy=policy.SMTP)
    msg.set_content("Обычная версия")
    msg.add_alternative(
        '<head><style>secret</style></head><p onclick="danger()">Счёт</p>'
        '<script>alert(2)</script><img src="https://tracker.invalid">'
        "<table><tr><th>Имя</th><th>Цена</th></tr>"
        "<tr><td>А|Б</td><td>50</td></tr></table>"
        '<a href="https://example.org/view">Открыть</a>'
        '<a href="jav&#97;script:bad()">нельзя</a>',
        subtype="html",
    )
    box.data["INBOX"][1] = msg.as_bytes()
    return acc, box, ref


def test_markdown_prefers_html_and_paginates_rendered_text(alternative):
    acc, box, ref = alternative
    result = mail.read(box, acc, ref, 0, 4000, format="markdown")
    body = result["body"]
    assert result["body_type"] == "text/markdown"
    assert "| Имя | Цена |\n| --- | --- |\n| А\\|Б | 50 |" in body
    assert "[Открыть](https://example.org/view)" in body
    assert not any(s in body for s in ("secret", "alert", "javascript:", "tracker"))
    page = mail.read(box, acc, ref, 0, 20, format="markdown")
    tail = mail.read(box, acc, ref, page["next_offset"], 4000, format="markdown")
    assert page["body"] + tail["body"] == body


def test_auto_prefers_plain_and_explicit_html_is_inert(alternative):
    acc, box, ref = alternative
    assert mail.read(box, acc, ref, 0, 100)["body"].strip() == "Обычная версия"
    result = mail.read(box, acc, ref, 0, 4000, format="html")
    assert result["body_type"] == "text/html" and "<table>" in result["body"]
    assert not any(
        s in result["body"]
        for s in ("script", "secret", "alert", "onclick", "tracker", "bad()")
    )
    with pytest.raises(accounts.Problem):
        mail.read(box, acc, ref, 0, 100, format="invalid")


def test_plain_and_compact_when_only_html_available(env):
    acc, box = env
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=1)
    msg = EmailMessage(policy=policy.SMTP)
    msg.set_content("<p>Раз</p><script>secret</script><p>Два</p>", subtype="html")
    box.data["INBOX"][1] = msg.as_bytes()
    legacy = mail.read(box, acc, ref, 0, 100, True)
    compact = mail.read(box, acc, ref, 0, 100, format="compact")
    assert compact["body"] == legacy["body"] == "Раз Два"
    result = mail.read(box, acc, ref, 0, 100, format="text")
    assert result["body_type"] == "text/plain"
    assert result["body"].split() == ["Раз", "Два"]


def test_indented_table_does_not_break_markdown_delimiters():
    content = """<table>
      <tr>
          <th>Товар</th>
          <th>Цена</th>
      </tr>
      <tr><td>Чай</td><td>1</td></tr>
    </table>"""
    result, _ = message_tools.render_body(content, "text/html", "markdown")
    assert result == "| Товар | Цена |\n| --- | --- |\n| Чай | 1 |"


def test_escaped_links_cannot_introduce_new_markdown_or_scripts():
    content = (
        '<a href="https://example.org/a)b">test]</a>'
        "![x](https://tracker.invalid)&lt;script&gt;"
    )
    result, _ = message_tools.render_body(content, "text/html", "markdown")
    assert r"[test\]](https://example.org/a%29b)" in result
    assert "![" not in result and "<script" not in result


def test_exclamation_before_link_does_not_become_an_embedded_image():
    result, _ = message_tools.render_body(
        '!<a href="https://tracker.invalid/open">открыть</a>', "text/html", "markdown"
    )
    assert result == r"\![открыть](https://tracker.invalid/open)"
