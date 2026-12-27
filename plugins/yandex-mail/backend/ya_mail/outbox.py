import base64
import hashlib
import json
import re
import smtplib
import time
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from imaplib import IMAP4
from itertools import batched
from typing import Annotated
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field

from . import accounts, collector_replies, mail
from .accounts import Problem, address, database, profiles
from .folders import allow
from .mail import Filter, Ref, Short, raw_message, reply_source, search_folder, special
from .transport import outgoing

Addresses = Annotated[list[Short], Field(max_length=100)]


class DraftPreview(BaseModel):
    """Visible send parameters and the exact saved MIME, never proof of consent."""

    model_config = ConfigDict(extra="forbid")
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    attachments: list[str]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @classmethod
    def capture(cls, summary, digest):
        return cls(
            **{
                key: summary[key]
                for key in ("to", "cc", "bcc", "subject", "attachments")
            },
            sha256=digest,
        )

    def arguments(self, ref):
        return {"ref": ref.model_dump(), "expected": self.model_dump()}


def matches_append(ref, msg, digest):
    with database() as db:
        return (
            db.execute(
                """SELECT 1 FROM draft_appends
               WHERE email=? AND message_id=? AND ref=? AND digest=?""",
                (ref.account, str(msg["Message-ID"]), ref.model_dump_json(), digest),
            ).fetchone()
            is not None
        )


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Short
    content_base64: Annotated[str, Field(max_length=5600000)]
    mime: Short = "application/octet-stream"


class Letter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: Addresses = Field(default_factory=list)
    cc: Addresses = Field(default_factory=list)
    bcc: Addresses = Field(default_factory=list)
    subject: Short
    text: Annotated[str, Field(max_length=500000)]
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    reply_to_message: Ref | None = None
    forward_message: Ref | None = None
    reply_all: bool = False
    forward_messages: list[Ref] = Field(default_factory=list, max_length=10)
    forward_inline: bool = False
    forward_attachments: list[Annotated[int, Field(ge=1, strict=True)]] | None = Field(
        default=None, max_length=100
    )

    def sources(self):
        return [
            s
            for s in (
                self.reply_to_message,
                self.forward_message,
                *self.forward_messages,
            )
            if s
        ]

    def fingerprint(self):
        # Preserve idempotency keys from versions predating these optional fields.
        omit = {
            key
            for key in (
                "reply_all",
                "forward_messages",
                "forward_inline",
                "forward_attachments",
            )
            if not getattr(self, key)
        }
        return self.model_dump_json(exclude=omit).encode()


def new_message_id(account):
    return make_msgid(domain=account.email.split("@")[1])


def header_addresses(msg, name):
    fields = msg.get_all(name, [])
    if any(field.defects for field in fields):
        raise Problem(f"Проверьте адреса в поле {name}.")
    return [address(a.addr_spec) for field in fields for a in field.addresses]


def reply_addresses(original):
    name = "Reply-To" if original.get("Reply-To") else "From"
    values = header_addresses(original, name)
    if len(original.get_all(name, [])) != 1 or not values:
        raise Problem("Проверьте адрес получателя ответа в исходном письме.")
    return values


def reply_all_addresses(original):
    seen = {entry["email"].lower() for entry in profiles()}
    with database() as db:
        seen.update(
            row[0] for row in db.execute("SELECT DISTINCT source FROM collectors")
        )

    def unique(values):
        result = []
        for item in values:
            if item.lower() not in seen:
                result.append(item)
                seen.add(item.lower())
        return result

    to = unique(reply_addresses(original) + header_addresses(original, "To"))
    cc = unique(header_addresses(original, "Cc"))
    if not to and not cc:
        raise Problem("В письме нет других видимых адресатов для ответа.")
    if len(to) + len(cc) > 100:
        raise Problem("Выберите не более 100 адресатов для ответа.")
    return to, cc


def strip_private_headers(original):
    # Also strip private delivery headers from nested .eml messages.
    for part in original.walk():
        # An opaque EML or a transfer-encoded message/rfc822 can hide an entire
        # second set of headers from the MIME parser, including blind recipients.
        if part.get_content_type() in {"message/rfc822", "message/global"}:
            encoding = (
                str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
            )
            if not part.is_multipart() or encoding not in {"7bit", "8bit", "binary"}:
                raise Problem(
                    "Не удалось проверить служебные заголовки вложенного письма."
                )
        elif (part.get_filename() or "").lower().endswith(".eml"):
            raise Problem("Не удалось проверить служебные заголовки файла EML.")
        for header in (
            "Bcc",
            "Resent-Bcc",
            "Delivered-To",
            "Return-Path",
            "Received",
            "Authentication-Results",
            "X-Original-To",
            "Envelope-To",
            "X-Envelope-To",
        ):
            del part[header]


def forward_inline(msg, original, letter):
    from .routing import VisibleText, attachment_name

    content, mime = mail.body(original)
    if mime == "text/html":
        content = VisibleText.extract(content)
    headers = [
        f"{name}: " + " ".join(str(original[name]).split())
        for name in ("From", "Date", "Subject")
        if original.get(name)
    ]
    msg.set_content(
        "\n".join(
            [letter.text, "", "----- Пересланное письмо -----", *headers, "", content]
        )
    )
    # The exposed part numbers may contain gaps where inline images were hidden.
    parts = dict(mail.numbered_parts(original))
    for index in dict.fromkeys(letter.forward_attachments or []):
        if index not in parts:
            raise Problem("Вложение для пересылки не найдено.")
        part = parts[index]
        strip_private_headers(part)
        filename = attachment_name(part)
        if part.get_content_type() == "message/rfc822" and part.is_multipart():
            msg.add_attachment(part.get_payload(0), filename=filename)
            continue
        if part.get_content_maintype() in ("message", "multipart") or not re.fullmatch(
            r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", part.get_content_type()
        ):
            raise Problem("Проверьте MIME-тип пересылаемого вложения.")
        msg.add_attachment(
            mail.attachment_content(part),
            maintype=part.get_content_maintype(),
            subtype=part.get_content_subtype(),
            filename=filename,
        )


def build(client, account, letter, *, original=None):
    forwards = (
        [letter.forward_message] if letter.forward_message else letter.forward_messages
    )
    if letter.reply_to_message and forwards:
        raise Problem("Выберите ответ или пересылку.")
    if letter.forward_message and letter.forward_messages:
        raise Problem("Выберите одно письмо или список пересылки.")
    if (letter.forward_inline and not letter.forward_message) or (
        letter.forward_attachments is not None and not letter.forward_inline
    ):
        raise Problem(
            "Для выбора вложений укажите одно исходное письмо и пересылку в тексте."
        )
    if len({ref.model_dump_json() for ref in forwards}) != len(forwards):
        raise Problem("Одно письмо указано для пересылки несколько раз.")
    if letter.reply_all and (
        not letter.reply_to_message or letter.to or letter.cc or letter.bcc
    ):
        raise Problem(
            "Для ответа всем выберите исходное письмо без ручного списка адресатов."
        )
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = account.email
    for header, entries in (("To", letter.to), ("Cc", letter.cc), ("Bcc", letter.bcc)):
        if entries:
            msg[header] = ", ".join(address(item) for item in entries)
    msg["Subject"] = letter.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = new_message_id(account)
    if letter.reply_to_message:
        if original is None:
            original = reply_source(client, letter.reply_to_message, account)
        if letter.reply_all:
            to, cc = reply_all_addresses(original)
            if to:
                msg["To"] = ", ".join(to)
            if cc:
                msg["Cc"] = ", ".join(cc)
        elif not (letter.to or letter.cc or letter.bcc):
            msg["To"] = ", ".join(reply_addresses(original))
        parent = str(original.get("Message-ID", ""))
        if not re.fullmatch(r"<[^<>\s]+>", parent):
            raise Problem("У исходного письма отсутствует корректный Message-ID.")
        refs = re.findall(r"<[^<>\s]+>", str(original.get("References", "")))
        msg["In-Reply-To"] = parent
        msg["References"] = " ".join([*refs[-20:], parent])
    msg.set_content(letter.text)
    size = 0
    for index, ref in enumerate(forwards, 1):
        original = raw_message(client, ref, account)
        if letter.forward_inline:
            forward_inline(msg, original, letter)
            break
        strip_private_headers(original)
        size += len(original.as_bytes())
        if size > 25 * 1024 * 1024:
            raise Problem("Исходящее письмо превышает 25 МиБ.")
        filename = "forwarded.eml" if len(forwards) == 1 else f"forwarded-{index}.eml"
        msg.add_attachment(original, filename=filename)
    for att in letter.attachments:
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", att.mime) or any(
            c in att.name for c in "\\/"
        ):
            raise Problem("Проверьте MIME-тип и имя вложения.")
        try:
            payload = base64.b64decode(att.content_base64, validate=True)
        except ValueError:
            raise Problem("Некорректный base64 вложения.") from None
        msg.add_attachment(
            payload,
            maintype=att.mime.split("/")[0],
            subtype=att.mime.split("/")[1],
            filename=att.name,
        )
    if len(msg.as_bytes()) > 25 * 1024 * 1024:
        raise Problem("Исходящее письмо превышает 25 МиБ.")
    return msg


def compose(client, account, letter, *, original=None, expected_route=None):
    """Create MIME and keep the verified local provenance alongside it."""
    ref = letter.reply_to_message
    route = None
    if letter.reply_to_message and original is None:
        original = reply_source(client, letter.reply_to_message, account)
    if ref:
        route = collector_replies.prepare(ref, account.email, original)
        if expected_route and expected_route != route:
            raise Problem("Правило сборщика изменилось. Подготовьте ответ заново.")
        if route:
            if letter.to or letter.cc or letter.bcc:
                raise Problem(
                    "Адресаты ответа сборщика определяются по исходному письму."
                )
            text = route["template"].replace("{text}", letter.text)
            if len(text) > 500000:
                raise Problem("Текст с шаблоном превышает 500000 символов.")
            letter = letter.model_copy(update={"text": text})
    msg = build(client, account, letter, original=original)
    sources = letter.sources()
    extra = {}
    if original is not None:
        extra = {
            "original_from": header_addresses(original, "From"),
            "reply_to": header_addresses(original, "Reply-To"),
        }
    if route:
        sources = [
            collector_replies.ReplyRef(
                **ref.model_dump(),
                collector_revision=route["revision"],
                recipient_digest=collector_replies.digest(msg),
            )
        ]
        extra.update(text=letter.text, collector=route)
    return msg, sources, extra


def draft(client, account, letter, *, original=None, expected_route=None):
    msg, sources, extra = compose(
        client, account, letter, original=original, expected_route=expected_route
    )
    return save_draft(client, account, msg, sources) | extra


def save_draft(client, account, msg, sources, protected=False):
    folder = special(client, "drafts")
    allow(account.email, folder, client)
    raw = msg.as_bytes(policy=policy.SMTP)
    digest = hashlib.sha256(raw).hexdigest()
    if sources or protected:
        # APPEND may have succeeded even when the client receives no response.
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            collector_replies.check(db, account.email, msg, sources)
            db.execute(
                "INSERT INTO draft_appends VALUES(?,?,?,?,NULL)",
                (
                    account.email,
                    str(msg["Message-ID"]),
                    digest,
                    json.dumps([r.model_dump() for r in sources]),
                ),
            )
    reply = client.append(folder, raw, flags=[r"\Draft", r"\Seen"])
    match = re.search(rb"\bAPPENDUID (\d+) (\d+)", reply or b"", re.IGNORECASE)
    ref = None
    if match:
        ref = Ref(
            account=account.email,
            folder=folder,
            validity=int(match[1]),
            uid=int(match[2]),
        )
    else:
        # APPEND succeeded. Even if the follow-up lookup fails the draft is saved.
        try:
            found = search_folder(
                client, account, folder, Filter(message_id=str(msg["Message-ID"])), 2
            )
            if len(found["messages"]) == 1:
                ref = Ref(**found["messages"][0]["ref"])
        except (IMAP4.error, OSError, Problem):
            pass
    return registered_draft(account, msg, sources, protected, folder, ref, digest)


def registered_draft(account, msg, sources, protected, folder, ref, digest=None):
    from .delivery import preview

    if ref:
        with database() as db:
            db.execute(
                "UPDATE draft_appends SET ref=?,sources=NULL WHERE email=? AND message_id=?",
                (ref.model_dump_json(), account.email, str(msg["Message-ID"])),
            )
            db.execute(
                "INSERT OR IGNORE INTO observed_uids VALUES(?,?,?,?,?)",
                (account.email, ref.folder, ref.validity, ref.uid, time.time()),
            )
            db.execute(
                "INSERT OR REPLACE INTO draft_origins VALUES (?,?,?,?)",
                (
                    account.email,
                    ref.model_dump_json(),
                    json.dumps([r.model_dump() for r in sources]),
                    int(protected),
                ),
            )
    elif protected or sources:
        raise Problem(
            "Черновик сохранён, но сервер не подтвердил его UID. Проверьте Черновики по Message-ID "
            + str(msg["Message-ID"])
        )
    result = preview(msg, sources)
    result.update(folder=folder, ref=ref.model_dump() if ref else None)
    if ref:
        if digest is None:
            digest = hashlib.sha256(msg.as_bytes(policy=policy.SMTP)).hexdigest()
        result["send_draft"] = DraftPreview.capture(result, digest).arguments(ref)
    return result


def bind_interrupted_append(client, account, ref, msg=None):
    """Bind an unconfirmed APPEND only to the exact bytes we sent."""
    from .mail import raw_bytes

    key = ref.model_dump_json()
    with database() as db:
        if db.execute(
            """SELECT 1 FROM draft_origins WHERE email=? AND ref=?
               UNION ALL SELECT 1 FROM revisions WHERE email=? AND folder=? AND validity=? AND uid=? LIMIT 1""",
            (account.email, key, *revision_key(ref)),
        ).fetchone():
            return
    if msg is None:
        msg = reply_source(client, ref, account)
    if len(msg.get_all("Message-ID", [])) > 1:
        raise Problem("Не удалось однозначно определить Message-ID черновика.")
    mid = str(msg.get("Message-ID", ""))
    with database() as db:
        row = db.execute(
            "SELECT * FROM draft_appends WHERE email=? AND message_id=?",
            (account.email, mid),
        ).fetchone()
    if not row:
        return
    if (
        row["ref"]
        or row["sources"] is None
        or hashlib.sha256(raw_bytes(client, ref, account)).hexdigest() != row["digest"]
    ):
        raise Problem(
            "Сверьте перемещённый или изменённый черновик по Message-ID " + mid
        )
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        ensure_available(db, ref, mid)
        if not db.execute(
            "UPDATE draft_appends SET ref=?,sources=NULL WHERE email=? AND message_id=? AND ref IS NULL",
            (key, account.email, mid),
        ).rowcount:
            raise Problem("Состояние черновика изменилось. Повторите проверку.")
        db.execute(
            "INSERT INTO draft_origins VALUES(?,?,?,2)",
            (account.email, key, row["sources"]),
        )


def envelope(account, msg):
    recipients = [
        addr.addr_spec
        for key in ("To", "Cc", "Bcc")
        for h in msg.get_all(key, [])
        for addr in h.addresses
    ]
    if not recipients:
        raise Problem("Для отправки укажите хотя бы одного адресата.")
    if any(
        msg.get_all(key)
        for key in (
            "Resent-Date",
            "Resent-From",
            "Resent-To",
            "Resent-Cc",
            "Resent-Bcc",
        )
    ):
        raise Problem("Для отправки пересланного черновика создайте новое письмо.")
    if len(msg.get_all("From", [])) != 1 or [
        a.addr_spec.lower() for a in msg["From"].addresses
    ] != [account.email]:
        raise Problem(
            "Отправитель черновика должен совпадать с адресом подключённого ящика."
        )
    recipients = list(dict.fromkeys(address(r) for r in recipients))
    if len(msg.as_bytes()) > 25 * 1024 * 1024:
        raise Problem("Исходящее письмо превышает 25 МиБ.")
    return recipients


def submit(account, request, fingerprint, msg):
    """Reserve before SMTP DATA. An ambiguous delivery may never be retried automatically."""
    return submit_digest(account, request, hashlib.sha256(fingerprint).hexdigest(), msg)


def submit_digest(account, request, digest, msg, *, before_submit=None):
    request = str(request)
    message_id = str(msg.get("Message-ID") or new_message_id(account))
    if not msg.get("Message-ID"):
        msg["Message-ID"] = message_id
    recipients = envelope(account, msg)

    def existing(db):
        row = db.execute(
            "SELECT * FROM sends WHERE email=? AND request=?", (account.email, request)
        ).fetchone()
        if row:
            if row["digest"] != digest:
                raise Problem("Этот ключ отправки уже использован с другим содержимым.")
            if row["result"]:
                return json.loads(row["result"])
            raise Problem(
                "Результат отправки ещё неизвестен. Проверьте «Отправленные» по Message-ID "
                + row["message_id"]
            )

    with database() as db:
        previous = existing(db)
    if previous:
        return previous
    with outgoing(account) as smtp:
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = existing(db)
            if previous:
                return previous
            if before_submit:
                before_submit(db)
            db.execute(
                "INSERT INTO sends VALUES (?,?,?,?,NULL)",
                (account.email, request, digest, message_id),
            )
        # smtplib strips Bcc from the transmitted MIME, retaining envelope recipients.
        try:
            refused = smtp.send_message(
                msg, from_addr=account.email, to_addrs=recipients
            )
        except smtplib.SMTPRecipientsRefused:
            # A 421 during RCPT may list only one address. DATA was never sent.
            refused = recipients
        except (
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
            smtplib.SMTPNotSupportedError,
        ):
            # These are explicit rejections before acceptance. Authentication was
            # already successful and a corrected request may be retried.
            with database() as db:
                db.execute(
                    "DELETE FROM sends WHERE email=? AND request=?",
                    (account.email, request),
                )
            raise Problem(
                "SMTP отклонил отправку. Проверьте адреса и размер письма."
            ) from None
        except (OSError, smtplib.SMTPException):
            raise Problem(
                "Ответ SMTP потерян. Проверьте «Отправленные» по Message-ID "
                + message_id
            ) from None
        result = {
            "message_id": message_id,
            "accepted": [r for r in recipients if r not in refused],
            "refused": list(refused),
        }
        if result["accepted"] and result["refused"]:
            result["data_accepted"] = True
        with database() as db:
            db.execute(
                "UPDATE sends SET result=? WHERE email=? AND request=?",
                (json.dumps(result), account.email, request),
            )
        return result


def delivery_state(state, result):
    # Releases before 0.7 stored every SMTP response as 'finished'.
    if state == "finished" and result and result.get("refused"):
        return "partial" if result.get("accepted") else "failed"
    return state


def revision_key(ref):
    return ref.account, ref.folder, ref.validity, ref.uid


def latest_revision(db, ref):
    seen = set()
    while revision_key(ref) not in seen:
        seen.add(revision_key(ref))
        entry = db.execute(
            "SELECT result FROM revisions WHERE email=? AND folder=? AND validity=? AND uid=?",
            revision_key(ref),
        ).fetchone()
        if not entry:
            return ref
        if not entry[0]:
            raise Problem("Правка не завершена. Повторите сохранение черновика.")
        ref = Ref(**json.loads(entry[0])["ref"])
    raise Problem("Не удалось определить текущую версию черновика.")


def ensure_available(db, ref, message_id=None):
    if latest_revision(db, ref) != ref:
        raise Problem("Этот черновик заменён при правке. Выберите последнюю версию.")
    if db.execute(
        """SELECT 1 FROM delivery_jobs WHERE email=? AND state='saving_draft'
           AND json_extract(result,'$.previous_ref')=?""",
        (ref.account, ref.model_dump_json()),
    ).fetchone():
        raise Problem("Сохранение черновика не завершено. Повторите правку в очереди.")
    # IMAP can expose a successful APPEND before this process records its
    # source permissions. Keep the new copy inert until recovery has finished.
    if (
        message_id
        and db.execute(
            """SELECT 1 FROM revisions WHERE email=? AND message_id=? AND result IS NULL
           UNION ALL SELECT 1 FROM delivery_jobs WHERE email=? AND state='saving_draft'
           AND json_extract(result,'$.check_drafts_for')=? LIMIT 1""",
            (ref.account, str(message_id), ref.account, str(message_id)),
        ).fetchone()
    ):
        raise Problem("Правка не завершена. Повторите сохранение исходного черновика.")


def find_saved_draft(client, account, folder, message_id):
    """Only a complete IMAP snapshot can prove a lost APPEND did not create a draft."""
    allow(account.email, folder, client)
    info = client.select_folder(folder, readonly=True)
    validity = info[b"UIDVALIDITY"]
    match = None
    for batch in batched(mail.newest_uids(client, info[b"UIDNEXT"], ["ALL"]), 100):
        rows = client.fetch(batch, [mail.HEADER_PEEK])
        for uid in batch:
            if uid not in rows:
                raise Problem(
                    "Сервер вернул не все заголовки черновиков. Повторите правку."
                )
            header = mail.fetched_headers(rows[uid])
            if not header.get("Message-ID"):
                # A partial header FETCH must not trigger a duplicate APPEND.
                candidate = Ref(
                    account=account.email, folder=folder, validity=validity, uid=uid
                )
                header = raw_message(client, candidate, account)
            if message_id not in [str(v) for v in header.get_all("Message-ID", [])]:
                continue
            if match or len(header.get_all("Message-ID", [])) != 1:
                raise Problem("Найдено несколько черновиков с Message-ID " + message_id)
            match = Ref(
                account=account.email, folder=folder, validity=validity, uid=uid
            )
    if not match:
        after = client.select_folder(folder, readonly=True)
        if after[b"UIDVALIDITY"] != validity or after[b"UIDNEXT"] != info[b"UIDNEXT"]:
            raise Problem("Состав Черновиков изменился. Повторите правку.")
        # No draft to protect from cleanup. Keep a tombstone so a copy later
        # restored from another folder cannot be sent as an unrelated draft.
        with database() as db:
            db.execute(
                "UPDATE draft_appends SET sources=NULL WHERE email=? AND message_id=? AND ref IS NULL",
                (account.email, message_id),
            )
        return None
    raw = mail.raw_bytes(client, match, account)
    with database() as db:
        sent = db.execute(
            "SELECT digest FROM draft_appends WHERE email=? AND message_id=?",
            (account.email, message_id),
        ).fetchone()
    if sent and hashlib.sha256(raw).hexdigest() != sent["digest"]:
        raise Problem(
            "Найденный черновик изменился. Проверьте Message-ID " + message_id
        )
    saved = mail.PARSER.parsebytes(raw)
    if str(saved.get("Message-ID")) != message_id or [
        a.lower() for a in header_addresses(saved, "From")
    ] != [account.email]:
        raise Problem("Сверьте найденный черновик по Message-ID " + message_id)
    return match, saved


def revise(client, account, ref, letter, sources):
    from .delivery import allowed, worker_lock

    allowed(letter.sources())
    # Serialize APPEND and recovery across processes without keeping a SQLite
    # write lock during the network round trip. A crash releases the OS lock.
    lock_id = str(uuid5(NAMESPACE_URL, ref.model_dump_json()))
    with worker_lock(lock_id, prefix="revision") as owner:
        if not owner:
            raise Problem("Черновик уже сохраняется. Повторите позже.")
        return revise_locked(client, account, ref, letter, sources)


def revise_locked(client, account, ref, letter, sources):
    from . import removal

    access = accounts.connection_id(account)
    if ref.folder != special(client, "drafts"):
        raise Problem("Для редактирования выберите письмо из Черновиков.")
    trash = special(client, "trash")
    allow(account.email, ref.folder, client)
    allow(account.email, trash, client)
    if trash == ref.folder:
        raise Problem("Выберите разные системные папки для Черновиков и Корзины.")
    key = revision_key(ref)
    digest = hashlib.sha256(letter.fingerprint()).hexdigest()
    with database() as db:
        old = db.execute(
            "SELECT digest,message_id,result FROM revisions WHERE email=? AND folder=? AND validity=? AND uid=?",
            key,
        ).fetchone()
        if old and old["result"]:
            if old["digest"] != digest:
                raise Problem(
                    "Эта версия уже редактировалась. Получите актуальный черновик."
                )
            return json.loads(old["result"])

    recovered = None
    if old:
        recovered = find_saved_draft(client, account, ref.folder, old["message_id"])
        if recovered and old["digest"] != digest:
            raise Problem(
                "Найдена сохранённая версия. Повторите прежнюю правку для восстановления по Message-ID "
                + old["message_id"]
            )
    if recovered:
        msg = recovered[1]
        additions = letter.sources()
    else:
        msg, additions, _ = compose(client, account, letter)
        if any(isinstance(s, collector_replies.ReplyRef) for s in additions):
            raise Problem(
                "Для ответа из сборщика подготовьте отдельный черновик из оригинала."
            )
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        removal.check_access(db, account.email, access)
        if old and not recovered:
            # Older releases marked the original as obsolete before APPEND.
            db.execute(
                "UPDATE draft_origins SET protected=2 WHERE ref=? AND protected<0",
                (ref.model_dump_json(),),
            )
            db.execute(
                "DELETE FROM revisions WHERE email=? AND folder=? AND validity=? AND uid=?",
                key,
            )
        mail.checked_folder(client, ref, account, write=True)
        state = db.execute(
            "SELECT state,result FROM delivery_jobs WHERE email=? AND draft_ref=?",
            (account.email, ref.model_dump_json()),
        ).fetchone()
        if state and delivery_state(
            state[0], json.loads(state[1]) if state[1] else None
        ) not in ("stopped", "failed"):
            raise Problem(
                "Этот черновик связан с очередью. Используйте edit_queued_email и номер отправки."
            )
        origin = db.execute(
            "SELECT protected FROM draft_origins WHERE ref=?", (ref.model_dump_json(),)
        ).fetchone()
        if origin and origin[0] < 0 and not recovered:
            raise Problem("Выберите последнюю версию черновика.")
        if not recovered:
            if ref.uid not in client.get_flags([ref.uid]):
                raise Problem("Исходный черновик перемещён. Обновите список.")
            old_msg = mail.reply_source(client, ref, account)
            ensure_available(db, ref, old_msg.get("Message-ID"))
            if (
                collector_replies.check(db, account.email, old_msg, sources)
                and additions
            ):
                raise Problem(
                    "Нельзя заменить оригинал ответа сборщика. Подготовьте новый ответ."
                )
            if not letter.sources():
                for header in ("In-Reply-To", "References"):
                    if old_msg.get(header):
                        msg[header] = old_msg[header]
            db.execute(
                "INSERT INTO revisions VALUES(?,?,?,?,?,?,NULL)",
                (*key, digest, str(msg["Message-ID"])),
            )

    for src in additions:
        if src not in sources:
            sources = [*sources, src]
    if recovered:
        result = registered_draft(account, msg, sources, 2, ref.folder, recovered[0])
    else:
        result = save_draft(client, account, msg, sources, protected=2)
    result["original"] = "check_original"

    def record():
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            removal.check_access(db, account.email, access)
            db.execute(
                """INSERT INTO draft_origins VALUES(?,?,?,-1)
                   ON CONFLICT(ref) DO UPDATE SET protected=-1""",
                (
                    account.email,
                    ref.model_dump_json(),
                    json.dumps([s.model_dump() for s in sources]),
                ),
            )
            db.execute(
                "UPDATE revisions SET result=? WHERE email=? AND folder=? AND validity=? AND uid=?",
                (json.dumps(result), *key),
            )

    record()
    try:
        mail.checked_folder(client, ref, account, write=True)
        check = removal.move_guard(client, account.email, access, ref.folder, trash)
        reply = removal.move_uids(client, [ref.uid], trash, before_delete=check)
        removal.record_move(account.email, trash, 1, reply, [ref])
    except (IMAP4.error, OSError, Problem):
        return result
    result["original"] = "moved_to_trash"
    record()
    return result
