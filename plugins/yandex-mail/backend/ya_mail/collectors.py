"""Local policies for folders populated by the provider's own mail collector."""

import hashlib
import re
from urllib.parse import urlencode
from uuid import uuid4

from . import accounts, folders
from .accounts import Problem, address, database

HELP = "https://yandex.ru/support/yandex-360/customers/mail/ru/web/preferences/"
COLLECTORS = "https://mail.yandex.ru/#setup/collectors"
FILTERS = "https://mail.yandex.ru/#setup/filters"


def setup(source, account, folder):
    source, account = address(source).lower(), address(account).lower()
    configured(account)
    if folder.casefold() in {"inbox", *folders.SYSTEM_ROOTS} or not folder.strip():
        raise Problem("Укажите отдельную пользовательскую папку.")
    folders.allow(account, folder)
    if source == account:
        raise Problem(
            "Выберите другой источник, чтобы исключить циклическую пересылку."
        )
    domain = source.split("@")[1]
    steps = [
        f"В основном ящике {account} создайте отдельную папку «{folder}» или выберите существующую."
    ]
    if domain in {"gmail.com", "googlemail.com"}:
        steps += [
            (
                "В Gmail на компьютере откройте «Все настройки» → «Пересылка и POP/IMAP» или «Пересылка». "
                f"Добавьте {account} и лично подтвердите ссылку из письма Google в основном ящике. https://support.google.com/mail/answer/10957?hl=ru"
            ),
            "Вернитесь в Gmail, обновите настройки, включите пересылку копии, оставьте оригинал в Gmail и сохраните изменения.",
            (
                "Вместо пересылки можно выбрать только штатный сбор. Включите двухэтапную аутентификацию "
                "https://myaccount.google.com/security и создайте пароль на https://myaccount.google.com/apppasswords . "
                f"Введите 16 символов без пробелов только в сборщике Яндекса {COLLECTORS} . "
                f"Если пароль приложения недоступен, используйте пересылку. {HELP}gmail-collector"
            ),
        ]
    elif domain in {"yandex.ru", "ya.ru", "yandex.com", "yandex.by", "yandex.kz"}:
        steps += [
            (
                f"В основном ящике откройте {COLLECTORS} и выберите «Яндекс». Укажите {source}, "
                "нажмите «Подключить» и проверьте логин перед подтверждением на стороне Яндекса."
            ),
            (
                "Яндекс копирует структуру папок. Проверьте, в какие папки попадают письма, "
                "и назначьте каждый отдельный путь. Письма разных источников сначала разделите."
            ),
        ]
    else:
        steps += [
            f"У провайдера {domain} включите пересылку копии на {account}, подтвердите адрес и сохраните оригиналы.",
            (
                f"Другой вариант — штатный сборщик {COLLECTORS} . Используйте данные из справки провайдера, "
                "SSL и пароль приложения только в форме Яндекса. Выберите один способ доставки."
            ),
        ]
    steps += [
        (
            f"Для писем во Входящих откройте {FILTERS} → «Создать правило» → «Кому» → «совпадает с» "
            f"→ {source} → «Положить в папку» → «{folder}». Сохраните правило."
        ),
        (
            "Сохраните привязку в Ya-Ma и проверьте на известном письме, что оно пришло в нужную папку. "
            "Скрытые копии, псевдонимы и пересылки могут не совпасть с фильтром. "
            "Сбор занимает от нескольких минут до нескольких дней. Для срочных заявок лучше пересылка."
        ),
    ]
    return {
        "account": account,
        "source": source,
        "folder": folder,
        "steps": steps,
        "guide": HELP + "collector",
        "configured": False,
        "warning": "Не передавайте пароли в чат или Ya-Ma. Сбор не даёт права отправлять письма от имени источника.",
    }


def request_links(domain):
    domain = domain.lower()
    if (
        len(domain) > 253
        or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain
        )
        or domain.rsplit(".", 1)[1]
        in {
            "local",
            "corp",
            "mail",
            "intranet",
            "localhost",
            "internal",
            "lan",
            "test",
            "invalid",
            "example",
            "onion",
            "home",
            "arpa",
        }
    ):
        raise Problem(
            "Укажите только публичный домен почтового сервиса без адреса, URL и порта."
        )
    base = "https://github.com/grebennikovxyz/ya-mail-plugin/issues"
    draft = {
        "title": f"Настройка сборщика для {domain}",
        "body": f"Прошу добавить пошаговую инструкцию для сервиса {domain}.",
    }
    return {
        **draft,
        "submitted": False,
        "warning": "Ссылки передадут домен GitHub при открытии. Заявка будет публичной после публикации. Не указывайте личные данные и частные домены.",
        "search_url": base + "?" + urlencode({"q": f'is:issue in:title "{domain}"'}),
        "draft_url": base + "/new?" + urlencode(draft),
    }


def access_stamp(db, hub, source, sender):
    if not sender:
        return None
    parts = []
    for email in sorted({hub, source, sender}):
        row = db.execute(
            "SELECT mode,secret FROM accounts WHERE email=?", (email,)
        ).fetchone()
        if not row or (email in (source, sender) and row["mode"] != "send"):
            return None
        parts.append(accounts.revision_of(row["secret"]))
    return hashlib.sha256("".join(parts).encode()).hexdigest()


def entries(db, hub):
    result = {}
    for row in db.execute(
        "SELECT * FROM collectors WHERE email=? ORDER BY folder", (hub,)
    ):
        item = dict(row)
        stamp = item.pop("access_stamp")
        item["reply_enabled"] = bool(
            stamp and stamp == access_stamp(db, hub, row["source"], row["sender"])
        )
        result[row["folder"]] = item
    return result


def configured(hub):
    with database() as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM accounts WHERE email=?", (hub,)).fetchone():
            raise Problem("Сначала подключите основной ящик Яндекса.")
        return entries(db, hub)


def recipient_match(msg, route, routes):
    """Headers are a consistency check only. Never infer a sender from them."""
    visible = set()
    try:
        for name in ("To", "Cc"):
            fields = msg.get_all(name, [])
            if len(fields) > 1 or any(f.defects for f in fields):
                return False
            visible.update(
                address(a.addr_spec).lower() for f in fields for a in f.addresses
            )
    except (ValueError, AttributeError, IndexError):
        return False
    sources = {r["source"] for r in routes.values()}
    return visible.intersection(sources) == {route["source"]}


class Scan:
    """One hub, one catalog. Invalidate results if local permissions change."""

    def __init__(self, hub):
        self.hub = hub
        self.routes = configured(hub)
        if not self.routes:
            raise Problem(
                "У основного ящика нет привязанных папок. Сначала настройте сборщик."
            )
        self.permissions = folders.rules(hub)

    def check(self, folder, validity, db=None):
        if self.routes[folder]["validity"] != validity:
            raise Problem(
                "Изменилась UIDVALIDITY папки. Проверьте источник и обновите привязку."
            )
        if db is None:
            with database() as connection:
                return self.check(folder, validity, connection)
        if (
            self.permissions != folders.read_rules(db, self.hub)
            or not db.execute(
                "SELECT 1 FROM collectors WHERE email=? AND folder=? AND revision=?",
                (self.hub, folder, self.routes[folder]["revision"]),
            ).fetchone()
        ):
            raise Problem("Изменились настройки папок. Повторите проверку.")

    def annotate(self, folder, msg):
        route = self.routes[folder]
        match = recipient_match(msg, route, self.routes)
        return {"recipient_match": match, "can_reply": match and route["reply_enabled"]}


def save(client, acc, folder, source, sender, template, rules, revision):
    source = address(source).lower()
    sender = address(sender).lower() if sender is not None else None
    if source == acc.email:
        raise Problem("Источник должен отличаться от основного ящика.")
    if template.count("{text}") != 1 or re.search(
        r"[{}]", template.replace("{text}", "")
    ):
        raise Problem(
            "Укажите в шаблоне ровно одну подстановку {text} без других скобок."
        )
    items = folders.catalog(client, acc.email)
    folders.check_blocked_roots(items)
    item = next((i for i in items if i["folder"] == folder and i["selectable"]), None)
    if (
        not item
        or item["mode"] == "blocked"
        or folder.upper() == "INBOX"
        or folder.casefold() in folders.SYSTEM_ROOTS
        or any(role.lower() in folders.SYSTEM_ROLES for role in item["roles"])
    ):
        raise Problem(
            "Выберите существующую доступную пользовательскую папку для одного источника."
        )
    validity = client.select_folder(folder, readonly=True)[b"UIDVALIDITY"]
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        accounts.connection_id(acc)
        folders.allow(acc.email, folder)
        old = db.execute(
            "SELECT source,revision FROM collectors WHERE email=? AND folder=?",
            (acc.email, folder),
        ).fetchone()
        if (old["revision"] if old else None) != revision:
            raise Problem(
                "Настройка изменилась. Обновите список сборщиков и проверьте версию."
            )
        if old and old["source"] != source:
            raise Problem(
                "Чтобы сменить источник, сначала снимите прежнюю привязку папки."
            )
        stamp = access_stamp(db, acc.email, source, sender)
        if sender and not stamp:
            raise Problem(
                "Для ответа источник и отправитель должны быть подключены к Ya-Ma с правом отправки. Сохраните без отправителя для чтения."
            )
        db.execute(
            """INSERT OR REPLACE INTO collectors
            (email,folder,validity,source,sender,rules,template,revision,access_stamp)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                acc.email,
                folder,
                validity,
                source,
                sender,
                rules.strip(),
                template,
                uuid4().hex,
                stamp,
            ),
        )
        return entries(db, acc.email)[folder]


def remove(hub, folder, revision):
    with database() as db:
        if not db.execute(
            "DELETE FROM collectors WHERE email=? AND folder=? AND revision=?",
            (hub, folder, revision),
        ).rowcount:
            raise Problem(
                "Привязка отсутствует или изменилась. Обновите список сборщиков."
            )
    return {
        "account": hub,
        "folder": folder,
        "removed": True,
        "provider_changed": False,
    }
