import pytest
from ya_mail import accounts, folders, mail, server


def test_reconnect_invalidates_connections_without_exposing_secret(env):
    acc, _ = env
    old = accounts.current(acc.email)
    with accounts.database() as db:
        key = db.execute("SELECT secret FROM accounts").fetchone()[0]
    assert accounts.connection_id(old) != key
    accounts.save(acc)
    with pytest.raises(accounts.Problem):
        accounts.connection_id(old)


@pytest.mark.parametrize("cached", [False, True])
def test_attachment_page_stops_when_connection_changes_during_fetch(
    env, monkeypatch, cached
):
    acc, box = env
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
    if cached:
        server.read_attachment(ref, 1, count=1)
    method = "get_flags" if cached else "fetch"
    original = getattr(box, method)

    def reconnect(*args):
        data = original(*args)
        accounts.save(acc)
        return data

    monkeypatch.setattr(box, method, reconnect)
    with pytest.raises(accounts.Problem):
        server.read_attachment(ref, 1, offset=int(cached))


def test_one_mib_attachment_downloaded_in_sixteen_chunks_fetches_body_once(env):
    import base64
    from email.message import EmailMessage

    acc, box = env
    msg = EmailMessage()
    msg.set_content("Attached")
    data = bytes(range(256)) * 4096
    msg.add_attachment(data, maintype="application", subtype="pdf", filename="test.pdf")
    box.data["INBOX"][1] = msg.as_bytes()
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=1)
    pages = [server.read_attachment(ref, 1, i * 65536) for i in range(16)]
    assert pages[-1]["next_offset"] is None
    assert b"".join(base64.b64decode(page["base64"]) for page in pages) == data
    assert box.calls.count(("fetch", ("BODY.PEEK[]",))) == 1


def test_xlist_must_not_open_aggregate_or_ambiguous_trash(env, monkeypatch):
    acc, box = env
    monkeypatch.setattr(box, "has_capability", lambda name: name == "XLIST")
    monkeypatch.setattr(
        box,
        "list_folders",
        lambda: [
            ((), b"/", "Secret"),
            ((rb"\Trash",), b"/", "Trash"),
            ((), b"/", "All"),
        ],
    )
    monkeypatch.setattr(
        box,
        "xlist_folders",
        lambda: [((rb"\Trash",), b"/", "Deleted"), ((rb"\AllMail",), b"/", "All")],
        raising=False,
    )
    assert folders.verified_role(box, "trash") is None
    assert "All" not in [
        f["folder"] for f in folders.active(folders.catalog(box, acc.email))
    ]
    folders.update(acc.email, "Secret", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        folders.allow(acc.email, "All", box)
