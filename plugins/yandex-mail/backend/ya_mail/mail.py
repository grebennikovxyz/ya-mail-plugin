import base64
import hashlib
import re
import time
from contextvars import ContextVar
from datetime import date
from email import policy
from email.parser import BytesParser
from itertools import batched, islice
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from . import folders as folder_policy
from .accounts import Problem, connection_id, database

Short = Annotated[
    str, Field(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Number = Annotated[int, Field(ge=1, le=4294967295)]
PageSize = Annotated[int, Field(ge=1, le=100)]
ReadFormat = Literal["auto", "metadata", "compact", "text", "html", "markdown"]
MAX_MESSAGE = 32 * 1024 * 1024
HEADER = b"BODY[HEADER.FIELDS (DATE FROM TO CC REPLY-TO SUBJECT MESSAGE-ID REFERENCES IN-REPLY-TO)]"
HEADER_PEEK = HEADER.replace(b"BODY[", b"BODY.PEEK[").decode()
THREAD_BATCH = 600
PARSER = BytesParser(policy=policy.default)
READ_ONLY = ContextVar("ya_mail_read_only", default=False)


class Ref(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: Short
    folder: Short
    validity: Number
    uid: Number


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sender: Short | None = None
    recipient: Short | None = None
    cc: Short | None = None
    bcc: Short | None = None
    larger_than: Number | None = None
    smaller_than: Number | None = None
    has_attachment: bool | None = None
    attachment_name: Short | None = None
    attachment_type: Short | None = None
    subject: Short | None = None
    text: Short | None = None
    message_id: Short | None = None
    since: date | None = None
    before: date | None = None
    unread: bool | None = None
    starred: bool | None = None
    label: Short | None = None

    def criteria(self):
        terms = ["UNDELETED"]
        for key, value in (
            ("FROM", self.sender),
            ("TO", self.recipient),
            ("CC", self.cc),
            ("BCC", self.bcc),
            ("SUBJECT", self.subject),
            ("TEXT", self.text),
        ):
            if value:
                terms.extend([key, search_string(value)])
        if self.since:
            terms.extend(["SINCE", self.since])
        if self.before:
            terms.extend(["BEFORE", self.before])
        for term, size in (
            ("LARGER", self.larger_than),
            ("SMALLER", self.smaller_than),
        ):
            if size is not None:
                terms.extend([term, str(size)])
        if self.unread is not None:
            terms.append("UNSEEN" if self.unread else "SEEN")
        if self.starred is not None:
            terms.append("FLAGGED" if self.starred else "UNFLAGGED")
        if self.label:
            terms.extend(["KEYWORD", keyword(self.label)])
        return terms


def search_string(value):
    # IMAPClient quotes whitespace and sends non-ASCII as literals. Reject bare
    # syntax characters that its ASCII atom formatter would pass through.
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise Problem("В условии поиска есть управляющий символ.")
    if (
        value.isascii()
        and not any(c in value for c in ' "\\')
        and re.search(r"[(){}%*\]]", value)
    ):
        raise Problem("Уточните поисковую фразу без служебных символов IMAP.")
    return value


def keyword(label):
    if re.fullmatch(r"[A-Za-z0-9_.:+-]{1,96}", label) and not label.lower().startswith(
        "ym_"
    ):
        return label
    if (
        not label.strip()
        or len(label.encode()) > 100
        or any(ord(c) < 32 for c in label)
    ):
        raise Problem("Название метки должно занимать от 1 до 100 байт.")
    return "ym_" + base64.b32encode(label.encode()).decode().rstrip("=").lower()


def label_name(flag):
    name = flag.decode("ascii", "replace")
    if name.lower().startswith("ym_"):
        try:
            raw = name[3:].upper()
            return base64.b32decode(raw + "=" * (-len(raw) % 8)).decode()
        except ValueError:
            pass
    return name


def flags_view(flags):
    return {
        "flags": [f.decode("ascii", "replace") for f in flags],
        "labels": [label_name(f) for f in flags if not f.startswith((b"\\", b"$"))],
    }


def checked_folder(client, ref, account, write=False):
    if ref.account != account.email:
        raise Problem("Идентификатор письма относится к другому ящику.")
    folder_policy.allow(account.email, ref.folder, client)
    info = client.select_folder(ref.folder, readonly=not write)
    if info[b"UIDVALIDITY"] != ref.validity:
        raise Problem(
            "Папка изменилась. Повторите поиск, чтобы получить текущие идентификаторы."
        )
    return info


def fetched_headers(row):
    # Each FETCH requests one header section. Yandex may reorder its field names.
    raw = next(
        (v for k, v in row.items() if k.startswith(b"BODY[HEADER.FIELDS (")), None
    )
    if not isinstance(raw, bytes):
        raise Problem("IMAP-сервер не вернул запрошенные заголовки письма.")
    return PARSER.parsebytes(raw, headersonly=True)


def identifier_rows(client, uids):
    """Yandex may reject UID SEARCH HEADER. Only fetch identifier headers."""
    section = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES)]"
    for batch in batched(uids, 60):
        lo, hi = min(batch), max(batch)
        # Avoid long comma lists on Yandex, without scanning large sparse ranges.
        sequence = f"{lo}:{hi}" if hi - lo < 2 * len(batch) else batch
        rows = client.fetch(sequence, [section])
        for uid in batch:
            if uid not in rows:
                continue
            headers = fetched_headers(rows[uid])
            mid = re.search(r"<[^<>\s]+>", str(headers.get("Message-ID", "")))
            parents = " ".join(
                str(v)
                for k in ("In-Reply-To", "References")
                for v in headers.get_all(k, [])
            )
            hashes = [header_hash(mid[0]) if mid else "-"]
            hashes.extend(map(header_hash, re.findall(r"<[^<>\s]+>", parents)))
            yield uid, " ".join(hashes)


def newest_uids(client, ceiling, criteria):
    # Keep UID SEARCH lines below imaplib's response limit, including 10-digit UIDs.
    for hi in range(ceiling - 1, 0, -60000):
        lo = max(1, hi - 59999)
        yield from sorted(
            client.search([*criteria, "UID", f"{lo}:{hi}"], charset="UTF-8"),
            reverse=True,
        )


def matching_uids(
    client, account, folder, validity, filters, before=None, *, info=None
):
    if info is None:
        info = client.select_folder(folder, readonly=True)
    if info[b"UIDVALIDITY"] != validity:
        raise Problem("Папка изменилась. Повторите поиск.")
    ceiling = min(info[b"UIDNEXT"], before or info[b"UIDNEXT"])
    criteria = filters.model_copy(update={"label": None}).criteria()
    identities = set()
    server_flag = None
    if filters.label:
        flag = keyword(filters.label)
        advertised = {
            f.decode().lower()
            for f in (*info.get(b"FLAGS", ()), *info.get(b"PERMANENTFLAGS", ()))
        }
        with database() as db:
            identities = {
                r[0]
                for r in db.execute(
                    "SELECT identity FROM local_tags WHERE email=? AND flag=?",
                    (account.email, flag.lower()),
                )
            }
        if flag.lower() in advertised or r"\*" in advertised:
            server_flag = flag
        if not identities:
            if not server_flag:
                return
            criteria.extend(["KEYWORD", flag])
    if before is None and ceiling <= 60001:
        # One small search fits a single response. Keep the original Yandex
        # command, including the final literal for a UTF-8 search term.
        uids = sorted(client.search(criteria, charset="UTF-8"), reverse=True)
    else:
        uids = newest_uids(client, ceiling, criteria)
    if filters.message_id or identities:
        uids = by_identity(
            client,
            account,
            folder,
            validity,
            uids,
            filters.message_id,
            identities,
            server_flag,
        )
    if (
        filters.has_attachment is not None
        or filters.attachment_name
        or filters.attachment_type
    ):
        if filters.has_attachment is False and (
            filters.attachment_name or filters.attachment_type
        ):
            raise Problem("Имя и тип вложения требуют письма с вложением.")
        uids = filter_attachments(
            client,
            uids,
            filters.has_attachment is not False,
            filters.attachment_name,
            filters.attachment_type,
        )
    yield from uids


def by_identity(
    client, account, folder, validity, uids, message_id, identities, server_flag
):
    digest = None
    if message_id:
        value = message_id.strip()
        digest = header_hash(value if value.startswith("<") else f"<{value}>")
    budget = 2 * THREAD_BATCH
    for batch in batched(uids, 2 * THREAD_BATCH):
        # A local label is bound to this folder, validity and UID only.
        # Message-ID hashes shared by copies are never authorization to match.
        if digest:
            cached, indexed, remaining = indexed_headers(
                client, account, folder, validity, batch, budget
            )
            if remaining:
                raise Problem(
                    f"Продолжается точный поиск. Осталось проверить не менее {remaining} заголовков в папке. Повторите вызов с теми же параметрами."
                )
            budget -= indexed
        flags = client.get_flags(batch) if identities and server_flag else {}
        for uid in batch:
            if digest and cached.get(uid, "").partition(" ")[0] != digest:
                continue
            if (
                identities
                and tag_identity(folder, validity, uid) not in identities
                and (
                    not server_flag
                    or server_flag.lower().encode()
                    not in {f.lower() for f in flags.get(uid, ())}
                )
            ):
                continue
            yield uid


def header_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def tag_identity(folder, validity, uid):
    return f"uid:{validity}:{uid}:{folder}"


def local_labels(email, identities):
    keys = list(set(identities))
    if not keys:
        return {}
    with database() as db:
        slots = ",".join("?" for _ in keys)
        rows = db.execute(
            f"SELECT identity,flag FROM local_tags WHERE email=? AND identity IN ({slots}) ORDER BY flag",
            [email, *keys],
        )
        by_key = {}
        for key, flag in rows:
            by_key.setdefault(key, []).append(label_name(flag.encode()))
    return by_key


def filename_parameter(attributes):
    # Use the same email parser as message downloads for RFC 2231 continuations.
    fields = []
    for pair in batched(attributes or (), 2):
        if len(pair) != 2 or not isinstance(pair[0], bytes):
            raise Problem("Сервер вернул неполные сведения о вложении.")
        key, raw = pair
        if not re.fullmatch(rb"(?:file)?name(?:\*\d*)?\*?", key, re.IGNORECASE):
            continue
        if not isinstance(raw, bytes) or b"\r" in raw or b"\n" in raw:
            continue
        if not key.endswith(b"*"):
            raw = b'"' + raw.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'
        fields.append(b"filename" + key[key.lower().index(b"name") + 4 :] + b"=" + raw)
    if fields:
        raw = b"Content-Disposition: attachment; " + b"; ".join(fields) + b"\r\n\r\n"
        return PARSER.parsebytes(raw, headersonly=True).get_filename() or ""
    return None


def structure_parts(structure):
    """Mirror mime_parts() order, including inline parts, from IMAP BODYSTRUCTURE."""
    if not structure or len(structure) < 2:
        raise Problem("Сервер не вернул структуру вложений.")
    multipart = isinstance(structure[0], list)
    if multipart:
        kind = "multipart"
        index = 3
    else:
        kind = structure[0].decode("ascii", "replace").lower()
        index = 9 if kind == "text" else 11 if kind == "message" else 8
    subtype = structure[1].decode("ascii", "replace").lower()
    disposition = structure[index] if len(structure) > index else None
    params = structure[2] if len(structure) > 2 else None
    filename = filename_parameter(
        disposition[1] if disposition and len(disposition) > 1 else None
    )
    if filename is None:
        filename = filename_parameter(params)
    role = disposition[0].upper() if disposition else None
    attached = bool(filename) or kind == "message" or role == b"ATTACHMENT"
    if multipart and not attached:
        for part in structure[0]:
            yield from structure_parts(part)
        return
    content_id = not multipart and len(structure) > 3 and structure[3]
    if kind == "text" and not attached and not content_id:
        return
    inline = not attached and (bool(content_id) or role == b"INLINE")
    # BODYSTRUCTURE reports transfer-encoded octets, not the decoded file size.
    size = structure[6] if not multipart and len(structure) > 6 else None
    yield inline, {"name": filename, "type": f"{kind}/{subtype}", "bytes": size}


def has_attachment(structure, name=None, mime=None):
    """Match both selectors on one MIME part using only IMAP BODYSTRUCTURE."""
    return any(
        not inline
        and (not mime or mime.lower() == part["type"])
        and (not name or name.casefold() in (part["name"] or "").casefold())
        for inline, part in structure_parts(structure)
    )


def filter_attachments(client, uids, wanted, name=None, mime=None):
    for batch in batched(uids, 50):
        rows = client.fetch(batch, ["BODYSTRUCTURE"])
        for uid in batch:
            if uid in rows:
                structure = rows[uid].get(b"BODYSTRUCTURE")
                if not structure:
                    raise Problem("Сервер не вернул структуру вложений.")
                if has_attachment(structure, name, mime) == wanted:
                    yield uid


def indexed_headers(client, account, folder, validity, uids, budget):
    key = (account.email, folder, validity)
    cached = {}
    with database() as db:
        for page in batched(uids, 800):
            slots = ",".join("?" for _ in page)
            cached.update(
                db.execute(
                    f"SELECT uid,hashes FROM thread_headers WHERE email=? AND folder=? AND validity=? AND uid IN ({slots}) AND hashes!=''",
                    (*key, *page),
                )
            )
    missing = [uid for uid in uids if uid not in cached]
    new = missing[:budget]
    for batch in batched(new, THREAD_BATCH):
        folder_policy.allow(account.email, folder, client)
        fresh = dict(identifier_rows(client, batch))
        folder_policy.allow(account.email, folder, client)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            connection_id(account)
            db.executemany(
                "INSERT OR REPLACE INTO thread_headers VALUES(?,?,?,?,?)",
                [(*key, uid, hashes) for uid, hashes in fresh.items()],
            )
        cached.update(fresh)
    pending = len(uids) - len(cached)
    return cached, len(missing) - pending, pending


def summaries(client, account, folder, validity, uids, *, scan=None):
    if not uids:
        return []
    if scan:
        scan.check(folder, validity)
    rows = client.fetch(uids, [HEADER_PEEK, "FLAGS", "RFC822.SIZE"])
    from . import knowledge

    if scan:
        catalog = scan.catalog
    else:
        with database() as db:
            registered = db.execute(
                "SELECT 1 FROM accounts WHERE email=?", (account.email,)
            ).fetchone()
        catalog = folder_policy.catalog(client, account.email) if registered else []
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if scan:
            scan.check(folder, validity, db)
        if not READ_ONLY.get() and folder in knowledge.visible(
            db, account.email, catalog
        ):
            db.executemany(
                "INSERT OR IGNORE INTO observed_uids VALUES(?,?,?,?,?)",
                [(account.email, folder, validity, uid, time.time()) for uid in rows],
            )
            roles = {
                v.lower()
                for item in catalog
                if item["folder"] == folder
                for v in item["roles"]
            }
            if knowledge.mode(db, account.email) != "off" and not roles.intersection(
                {r"\drafts", r"\junk", r"\spam", r"\trash", r"\all"}
            ):
                for uid, row in rows.items():
                    msg = fetched_headers(row)
                    sent = r"\sent" in roles
                    if not sent or [
                        a for a, _ in knowledge.addresses(msg, ("From",))
                    ] == [account.email]:
                        knowledge.observe(
                            db,
                            account.email,
                            Ref(
                                account=account.email,
                                folder=folder,
                                validity=validity,
                                uid=uid,
                            ),
                            msg,
                            sent,
                        )
    result = []
    for uid in uids:
        row = rows.get(uid)
        if row is None:
            continue
        msg = fetched_headers(row)
        ref = Ref(account=account.email, folder=folder, validity=validity, uid=uid)
        item = summary(ref, row, msg)
        if scan:
            item.update(scan.annotate(folder, msg))
        result.append(item)
    attach_local_labels(account.email, result)
    if not scan and not READ_ONLY.get():
        knowledge.refresh_export(client, account)
    return result


def headers(msg):
    return {
        k: str(msg.get(k, ""))
        for k in (
            "Date",
            "From",
            "To",
            "Cc",
            "Reply-To",
            "Subject",
            "Message-ID",
            "In-Reply-To",
            "References",
        )
    }


def summary(ref, row, msg, *, nested=False):
    fields = headers(msg)
    return {
        "ref": ref.model_dump(),
        **({"headers": fields} if nested else fields),
        **flags_view(row.get(b"FLAGS", ())),
        "bytes": row.get(b"RFC822.SIZE"),
    }


def metadata_rows(client, account, folder, validity, uids, *, nested=False):
    """Fetch one page without accessing message bodies or updating learning state."""
    if not uids:
        return []
    rows = client.fetch(uids, [HEADER_PEEK, "FLAGS", "RFC822.SIZE", "BODYSTRUCTURE"])
    result = []
    for uid in uids:
        row = rows.get(uid)
        if row is None:
            continue
        ref = Ref(account=account.email, folder=folder, validity=validity, uid=uid)
        msg = fetched_headers(row)
        item = summary(ref, row, msg, nested=nested)
        item["attachments"] = []
        item["inline_parts"] = []
        for number, (inline, part) in enumerate(
            structure_parts(row.get(b"BODYSTRUCTURE")), 1
        ):
            key = "inline_parts" if inline else "attachments"
            item[key].append({"part": number, **part})
        result.append(item)
    attach_local_labels(account.email, result)
    return result


def attach_local_labels(email, result):
    keys = [
        tag_identity(r["ref"]["folder"], r["ref"]["validity"], r["ref"]["uid"])
        for r in result
    ]
    # Legacy tags were keyed only by Message-ID. Show candidates for manual
    # reassignment, never use them in filters or across a folder restriction.
    legacy = []
    restricted = any(
        mode == "blocked" for mode, _ in folder_policy.rules(email).values()
    )
    for item in result:
        mid = re.search(r"<[^<>\s]+>", item.get("headers", item)["Message-ID"])
        legacy.append(header_hash(mid[0]) if mid and not restricted else "")
    labels = {
        k: v
        for batch in batched([*keys, *legacy], 800)
        for k, v in local_labels(email, batch).items()
    }
    categories = {}
    if keys:
        with database() as db:
            for batch in batched(keys, 800):
                slots = ",".join("?" for _ in batch)
                categories.update(
                    db.execute(
                        f"SELECT identity,category FROM local_categories WHERE email=? AND identity IN ({slots})",
                        (email, *batch),
                    )
                )
    for item, key, previous in zip(result, keys, legacy):
        if key in categories:
            item["local_category"] = categories[key]
        item["local_labels"] = labels.get(key, [])
        item["labels"] = sorted(set(item["labels"] + item["local_labels"]))
        item["unverified_local_labels"] = sorted(
            set(labels.get(previous, [])) - set(item["labels"])
        )


def search_folder(
    client,
    account,
    folder,
    filters,
    limit,
    before_ref=None,
    *,
    ids_only=False,
    metadata=False,
    scan=None,
):
    folder_policy.allow(account.email, folder, None if scan else client)
    info = client.select_folder(folder, readonly=True)
    validity = info[b"UIDVALIDITY"]
    if scan:
        scan.check(folder, validity)
    if before_ref and (before_ref.folder, before_ref.account, before_ref.validity) != (
        folder,
        account.email,
        validity,
    ):
        raise Problem("Указатель страницы устарел или относится к другой папке.")
    stream = matching_uids(
        client,
        account,
        folder,
        validity,
        filters,
        before_ref.uid if before_ref else None,
        info=info,
    )
    uids = list(islice(stream, limit + 1))
    page = uids[:limit]
    if ids_only:
        messages = [
            {
                "ref": Ref(
                    account=account.email, folder=folder, validity=validity, uid=uid
                ).model_dump()
            }
            for uid in page
        ]
    elif metadata:
        messages = metadata_rows(client, account, folder, validity, page)
    else:
        messages = summaries(client, account, folder, validity, page, scan=scan)
    return {
        "messages": messages,
        "next_before": Ref(
            account=account.email, folder=folder, validity=validity, uid=page[-1]
        ).model_dump()
        if len(uids) > limit
        else None,
    }


def raw_bytes(client, ref, account):
    checked_folder(client, ref, account)
    sizes = client.fetch([ref.uid], ["RFC822.SIZE"])
    size = sizes.get(ref.uid, {}).get(b"RFC822.SIZE")
    if size is None:
        raise Problem("Письмо перемещено или удалено. Повторите поиск.")
    if size > MAX_MESSAGE:
        raise Problem(
            "Письмо больше 32 МиБ. Метаданные доступны через поиск, содержимое — в Почте."
        )
    rows = client.fetch([ref.uid], ["BODY.PEEK[]"])
    raw = rows.get(ref.uid, {}).get(b"BODY[]")
    if raw is None:
        raise Problem("Письмо перемещено или удалено. Повторите поиск.")
    return raw


def raw_message(client, ref, account):
    return PARSER.parsebytes(raw_bytes(client, ref, account))


def reply_source(client, ref, account):
    checked_folder(client, ref, account)
    row = client.fetch([ref.uid], [HEADER_PEEK, "FLAGS"]).get(ref.uid)
    if row is None:
        raise Problem("Письмо перемещено. Повторите поиск.")
    if b"FLAGS" not in row or any(
        flag.lower() == rb"\deleted" for flag in row[b"FLAGS"]
    ):
        raise Problem("Письмо помечено удалённым или недоступно. Повторите поиск.")
    return fetched_headers(row)


def mime_parts(msg):
    # Do not descend into attached messages when selecting downloadable parts.
    if (
        msg.get_content_disposition() == "attachment"
        or msg.get_filename()
        or msg.get_content_maintype() == "message"
        or (
            not msg.is_multipart()
            and (msg.get_content_maintype() != "text" or msg.get("Content-ID"))
        )
    ):
        yield msg
        return
    for child in msg.iter_parts():
        yield from mime_parts(child)


def is_inline(part):
    return (
        not part.get_filename()
        and part.get_content_disposition() != "attachment"
        and part.get_content_maintype() != "message"
        and (bool(part.get("Content-ID")) or part.get_content_disposition() == "inline")
    )


def numbered_parts(msg, *, include_inline=False):
    # Keep the old part numbers in saved references and idempotent Disk paths.
    for number, part in enumerate(mime_parts(msg), 1):
        if include_inline or not is_inline(part):
            yield number, part


def parts(msg):
    return (part for _, part in numbered_parts(msg))


def body(msg, *, prefer_html=False):
    item = msg.get_body(
        preferencelist=("html", "plain") if prefer_html else ("plain", "html")
    )
    if item is None:
        return "", "text/plain"
    raw = item.get_payload(decode=True) or b""
    try:
        content = raw.decode(item.get_content_charset() or "utf-8", "replace")
    except LookupError:
        content = raw.decode("utf-8", "replace")
    return content, item.get_content_type()


def attachments(msg, *, inline=False):
    return [
        {"part": i, "name": part.get_filename(), "type": part.get_content_type()}
        for i, part in numbered_parts(msg, include_inline=True)
        if is_inline(part) == inline
    ]


def attachment_content(part):
    data = part.get_payload(decode=True)
    if data is not None:
        return data
    if part.get_content_type() == "message/rfc822":
        return part.get_payload(0).as_bytes(policy=policy.SMTP)
    raise Problem("Этот составной MIME-объект нельзя скачать как отдельный файл.")


def read(
    client, account, ref, offset, count, compact=False, format: ReadFormat = "auto"
):
    from .knowledge import refresh_export, remember_read

    if format not in get_args(ReadFormat):
        raise Problem("Неизвестный формат чтения письма.")
    if format == "metadata":
        checked_folder(client, ref, account)
        items = metadata_rows(
            client, account, ref.folder, ref.validity, [ref.uid], nested=True
        )
        if not items:
            raise Problem("Письмо перемещено или удалено. Повторите поиск.")
        folder_policy.allow(account.email, ref.folder, client)
        connection_id(account)
        return items[0]
    raw = raw_bytes(client, ref, account)
    msg = PARSER.parsebytes(raw)
    content, mime = body(msg, prefer_html=format in {"html", "markdown"})
    if format == "auto" and compact:
        format = "compact"
    if format == "compact" and mime == "text/html":
        from .routing import VisibleText

        content = " ".join(VisibleText.extract(content).split())
        mime = "text/plain"
    elif format in {"text", "html", "markdown"}:
        from .message_tools import render_body

        content, mime = render_body(content, mime, format)
    flags = client.get_flags([ref.uid]).get(ref.uid)
    if flags is None:
        raise Problem("Письмо перемещено или удалено. Повторите поиск.")
    folder_policy.allow(account.email, ref.folder, client)
    connection_id(account)
    memory = None
    if not READ_ONLY.get():
        memory = remember_read(client, account, ref, msg)
        refresh_export(client, account)
    result = {
        "memory": memory,
        "ref": ref.model_dump(),
        **flags_view(flags),
        "headers": headers(msg),
        "body": content[offset : offset + count],
        "body_type": mime,
        "truncated": offset + count < len(content),
        "next_offset": offset + count if offset + count < len(content) else None,
        "attachments": attachments(msg),
        "inline_parts": attachments(msg, inline=True),
    }
    if (
        not READ_ONLY.get()
        and account.mode == "send"
        and not offset
        and not result["truncated"]
        and msg.get("In-Reply-To")
        and str(msg.get("From")) == account.email
    ):
        from . import delivery, outbox

        digest = hashlib.sha256(raw).hexdigest()
        if outbox.matches_append(ref, msg, digest) and ref.folder == special(
            client, "drafts"
        ):
            expected = outbox.DraftPreview.capture(delivery.preview(msg), digest)
            result["send_draft"] = expected.arguments(ref)
    attach_local_labels(account.email, [result])
    return result


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read: bool | None = None
    starred: bool | None = None
    add_labels: list[Short] = Field(default_factory=list, max_length=30)
    remove_labels: list[Short] = Field(default_factory=list, max_length=30)

    def flags(self):
        add = {keyword(name) for name in self.add_labels}
        remove = {keyword(name) for name in self.remove_labels}
        for value, flag in ((self.read, r"\Seen"), (self.starred, r"\Flagged")):
            if value is not None:
                (add if value else remove).add(flag)
        if {f.lower() for f in add} & {f.lower() for f in remove} or not (
            add or remove
        ):
            raise Problem("Укажите непустой набор непротиворечивых изменений.")
        return sorted(add), sorted(remove)


def modify(client, account, refs, changes, *, expected_remote=None):
    first, *rest = refs
    if any(
        (r.account, r.folder, r.validity)
        != (first.account, first.folder, first.validity)
        for r in rest
    ):
        raise Problem(
            "Для пакетной операции выберите письма из одной папки одного ящика."
        )
    info = checked_folder(client, first, account, write=True)
    add, remove = changes.flags()
    allowed = {flag.decode().lower() for flag in info.get(b"PERMANENTFLAGS", ())}

    def local_only(flag):
        return (
            not flag.startswith("\\")
            and flag.lower() not in allowed
            and r"\*" not in allowed
        )

    local_add = [flag for flag in add if local_only(flag)]
    local_remove = [keyword(name).lower() for name in changes.remove_labels]
    add = [flag for flag in add if not local_only(flag)]
    remove = [flag for flag in remove if not local_only(flag)]
    for flag in add + remove:
        if flag.lower() not in allowed and (
            flag.startswith("\\") or r"\*" not in allowed
        ):
            raise Problem(
                "Сервер не разрешает сохранять эту метку или флаг в выбранной папке."
            )
    uids = sorted({r.uid for r in refs})
    before = client.get_flags(uids)
    if set(before) != set(uids):
        raise Problem("Часть писем уже перемещена. Обновите подборку.")
    if expected_remote is not None:
        touched = {f.lower() for f in add + remove}
        if any(
            ({flag.decode().lower() for flag in before[uid]} ^ expected_remote[uid])
            & touched
            for uid in uids
        ):
            raise Problem("Метки уже изменились. Сверьте состояние перед продолжением.")

    def recheck():
        folder_policy.allow(account.email, first.folder, client)
        connection_id(account)

    keys = {}
    if changes.add_labels or changes.remove_labels:
        keys = {uid: tag_identity(first.folder, first.validity, uid) for uid in uids}
    if add:
        recheck()
        client.add_flags(uids, add, silent=True)
    if remove:
        recheck()
        client.remove_flags(uids, remove, silent=True)
    actual = client.get_flags(uids)
    changed = []
    for uid in uids:
        present = {f.decode().lower() for f in actual.get(uid, ())}
        if (
            uid not in actual
            or not all(f.lower() in present for f in add)
            or any(f.lower() in present for f in remove)
        ):
            raise Problem(
                "Сервер не подтвердил все флаги. Прочитайте их состояние перед повтором."
            )
        changed.append({"uid": uid, **flags_view(actual[uid])})
    if keys:
        recheck()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            connection_id(account)
            db.executemany(
                "DELETE FROM local_tags WHERE email=? AND flag=? AND identity=?",
                [
                    (account.email, flag, key)
                    for key in keys.values()
                    for flag in local_remove
                ],
            )
            db.executemany(
                "INSERT OR IGNORE INTO local_tags VALUES(?,?,?)",
                [
                    (account.email, flag, key)
                    for key in keys.values()
                    for flag in local_add
                ],
            )
        labels = local_labels(account.email, keys.values())
        for row in changed:
            row["local_labels"] = labels.get(keys[row["uid"]], [])
            row["labels"] = sorted(set(row["labels"] + row["local_labels"]))
    return changed


def special(client, role):
    flag = {
        "drafts": rb"\Drafts",
        "trash": rb"\Trash",
        "archive": rb"\Archive",
        "sent": rb"\Sent",
        "spam": rb"\Junk",
    }[role]
    folder = client.find_special_folder(flag)
    if not folder and client.has_capability("XLIST"):
        folder = next(
            (
                f
                for flags, _, f in client.xlist_folders()
                if flag.lower() in {v.lower() for v in flags}
            ),
            None,
        )
    if not folder:
        raise Problem(
            "Сервер не указал системную папку. Получите список папок и выберите нужную явно."
        )
    return folder
