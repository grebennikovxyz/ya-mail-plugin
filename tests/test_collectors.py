from urllib.parse import unquote_plus

import pytest
from ya_mail import accounts, server


def test_setup_without_external_credentials(env):
    acc, box = env
    for domain, expected in [
        ("gmail.com", "myaccount.google.com/apppasswords"),
        ("yandex.ru", "структур"),
        ("provider.org", "пересыл"),
    ]:
        guide = server.collector_setup("shop@" + domain, acc.email, "Заказы")
        assert expected in str(guide)
        assert "mail.yandex.ru/#setup/filters" in str(guide)
        assert "mail.yandex.ru/#setup/collectors" in str(guide)
        assert "github.com" not in str(guide)
        assert guide["configured"] is False
    assert not box.calls and not server.list_collectors(acc.email)["folders"]


def test_request_is_a_local_preview_only():
    result = server.service_request("FastMail.COM")
    assert result["submitted"] is False
    for name in ["search_url", "draft_url"]:
        url = unquote_plus(result[name])
        assert url.startswith("https://github.com/grebennikovxyz/ya-mail-plugin/issues")
        assert "fastmail.com" in url and "@" not in url
    for bad in [
        "a@b.org",
        "imap.example.net:993",
        "https://x.org",
        "x.com?a=1",
        "intranet",
        "corp.local",
        "127.0.0.1",
        "a\nb.org",
        "-bad.com",
        "a..b.net",
    ]:
        with pytest.raises(accounts.Problem):
            server.service_request(bad)


def test_collector_crud_and_detach(env):
    acc, box = env
    box.data.update({"Заказы": {}, "Заказы/Доставка": {}})
    source = "shop@gmail.com"
    row = server.set_collector(acc.email, "Заказы", source)
    assert row["reply_enabled"] is False
    assert row["source"] == source and row["validity"] == box.validity
    assert server.list_collectors(acc.email)["folders"] == [row]
    server.set_collector(acc.email, "Заказы/Доставка", source)
    assert len(server.list_collectors(acc.email)["folders"]) == 2
    with pytest.raises(accounts.Problem):
        server.set_collector(
            acc.email, "Заказы", source, sender=acc.email, revision=row["revision"]
        )
    with pytest.raises(accounts.Problem):
        server.set_collector(
            acc.email, "Заказы", "other@gmail.com", revision=row["revision"]
        )
    updated = server.set_collector(
        acc.email, "Заказы", source, rules="Кратко", revision=row["revision"]
    )
    with pytest.raises(accounts.Problem):
        server.remove_collector(acc.email, "Заказы", row["revision"])
    server.remove_collector(acc.email, "Заказы", updated["revision"])
    assert "Заказы" in box.data
    accounts.forget(acc.email)
    with accounts.database() as db:
        assert not db.execute("SELECT 1 FROM collectors").fetchall()


def test_only_dedicated_folders_and_enabled_senders(env):
    acc, box = env
    source = accounts.Account("other@example.org", "send", "fixture")
    accounts.save(source)
    box.data["Shop"] = {}
    for bad in ["INBOX", "Drafts", "Trash", "Archive", "Absent"]:
        with pytest.raises(accounts.Problem):
            server.set_collector(acc.email, bad, source.email)
    for template in ["missing", "{text}{text}", "{text.__class__}", "{bad}{text}"]:
        with pytest.raises(accounts.Problem):
            server.set_collector(acc.email, "Shop", source.email, template=template)
    with pytest.raises(accounts.Problem):
        server.set_collector(
            acc.email, "Shop", source.email, sender="unknown@example.org"
        )
    row = server.set_collector(acc.email, "Shop", source.email, sender=acc.email)
    assert row["reply_enabled"]
    accounts.save(accounts.Account(source.email, "read", "new"))
    assert not server.list_collectors(acc.email)["folders"][0]["reply_enabled"]
    with pytest.raises(accounts.Problem):
        server.set_collector(
            acc.email, "Shop", source.email, sender=acc.email, revision=row["revision"]
        )


def test_guide_wont_recommend_forwarding_to_an_unconnected_destination(env):
    with pytest.raises(accounts.Problem):
        server.collector_setup("source@gmail.com", "typo@example.org", "Orders")
    with pytest.raises(accounts.Problem):
        server.collector_setup("source@gmail.com", env[0].email, "INBOX")


@pytest.mark.parametrize(
    "domain", ["hr.corp", "finance.mail", "staging.intranet", "shop.home.arpa"]
)
def test_no_issue_links_for_private_suffixes(domain):
    with pytest.raises(accounts.Problem):
        server.service_request(domain)
