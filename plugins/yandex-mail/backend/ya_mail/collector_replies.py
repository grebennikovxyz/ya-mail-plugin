"""Collector provenance travels only in local draft and queue records."""

import hashlib
import json

from . import collectors
from .accounts import Problem, database
from .mail import Ref


class ReplyRef(Ref):
    # This subtype is never accepted as MCP input or serialized into the MIME.
    collector_revision: str
    recipient_digest: str


def load_sources(value):
    return [
        ReplyRef(**s) if "collector_revision" in s else Ref(**s)
        for s in json.loads(value)
    ]


def digest(msg):
    values = [
        [a.addr_spec.lower() for field in msg.get_all(h, []) for a in field.addresses]
        for h in ("To", "Cc", "Bcc")
    ]
    values.append([str(field) for field in msg.get_all("In-Reply-To", [])])
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def policy(db, ref, sender=None, original=None):
    routes = collectors.entries(db, ref.account)
    route = routes.get(ref.folder)
    if isinstance(ref, ReplyRef) and (
        not route or ref.collector_revision != route["revision"]
    ):
        raise Problem(
            "Правило сборщика изменилось. Подготовьте новый ответ из оригинала."
        )
    if not route:
        return None
    if ref.validity != route["validity"]:
        raise Problem("Папка сборщика изменилась. Проверьте привязку.")
    if not route["reply_enabled"]:
        raise Problem(
            "Папка сборщика доступна только для чтения. Проверьте подключение источника и отправителя с правом отправки и настройте правило заново."
        )
    if sender is not None and sender.strip().lower() != route["sender"]:
        raise Problem(
            "Отправитель отличается от правила сборщика. Сначала измените правило папки."
        )
    if original is not None and not collectors.recipient_match(original, route, routes):
        raise Problem(
            "Нужна ручная сверка получателя. Проверьте адрес источника и папку сборщика."
        )
    return route


def prepare(ref, sender, original):
    with database() as db:
        db.execute("BEGIN")
        return policy(db, ref, sender, original)


def check(db, email, msg, sources, draft=None, original=None):
    """Re-evaluate policy in the same transaction that authorizes queueing or SMTP."""
    bound = [s for s in sources if isinstance(s, ReplyRef)]
    if not bound and not ("In-Reply-To" in msg or "References" in msg):
        return None
    refs = [s for s in sources if s != draft]
    # Older edits could contain only previous queued drafts, without an original.
    if (
        not bound
        and db.execute(
            "SELECT 1 FROM collectors WHERE email=? OR source=? OR sender=? LIMIT 1",
            (email, email, email),
        ).fetchone()
        and all(
            db.execute(
                "SELECT 1 FROM delivery_jobs WHERE email=? AND draft_ref=? LIMIT 1",
                (s.account, s.model_dump_json()),
            ).fetchone()
            for s in refs
        )
    ):
        raise Problem(
            "У ответа нет проверенной ссылки на оригинал. Подготовьте ответ из исходного письма."
        )
    for ref in refs:
        route = policy(db, ref, email, original)
        if route and not isinstance(ref, ReplyRef):
            raise Problem(
                "Черновик предшествует правилу сборщика. Подготовьте новый ответ."
            )
    if not bound:
        return None
    ref = bound[0]
    if len(bound) != 1 or ref.recipient_digest != digest(msg):
        raise Problem(
            "Адресаты или ссылка на переписку изменились. Подготовьте новый ответ из оригинала."
        )
    if original is not None and (
        len(original.get_all("Message-ID", [])) != 1
        or str(original["Message-ID"]) != str(msg["In-Reply-To"])
    ):
        raise Problem("Исходное письмо изменилось. Проверьте папку сборщика.")
    return ref
