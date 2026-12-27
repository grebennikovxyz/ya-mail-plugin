"""UID-bound moves and permanent cleanup of server-advertised system folders."""

import json
import re
import time
from collections import defaultdict
from email.utils import getaddresses
from imaplib import IMAP4
from itertools import batched

from mcp.shared.exceptions import McpError
from pydantic import BaseModel, Field, ValidationError

from . import accounts, folders, mail
from .accounts import Problem, current, database, profiles
from .transport import mailbox


class ConfirmTrash(BaseModel):
    confirmation: str = Field(
        title="Введите фразу под списком писем", min_length=1, max_length=80
    )


def printable(value, limit=None):
    # Render a single line per message, including attacker-controlled headers, as quoted data.
    text = "".join(c if c.isprintable() else " " for c in str(value))
    if limit and len(text) > limit:
        text = text[: limit - 1] + "…"
    return json.dumps(text, ensure_ascii=False).replace("`", r"\u0060")


def needs_digest(client, dest, role):
    cleanup_flags = {r"\trash", r"\junk", r"\spam", r"\drafts"}
    target = dest.casefold()
    if (
        role in {"trash", "spam", "drafts"}
        or folders.SYSTEM_ROOTS.get(target) in cleanup_flags
    ):
        return True
    trash = set()
    spam = set()
    for flags, _, name in folders._listed(client):
        roles = {flag.decode().lower() for flag in flags}
        if name.casefold() == target and roles & cleanup_flags:
            return True
        if r"\trash" in roles:
            trash.add(name)
        if roles & {r"\junk", r"\spam"}:
            spam.add(name)
    # A named destination may be a cleanup folder with unverified roles.
    return len(trash) != 1 or len(spam) != 1


def inspect(client, acc, groups, folder, role):
    dest = folder or mail.special(client, role)
    folders.allow(acc.email, dest, client)
    result = []
    for refs in groups.values():
        mail.checked_folder(client, refs[0], acc)
        uids = [r.uid for r in refs]
        rows = mail.summaries(client, acc, refs[0].folder, refs[0].validity, uids)
        if len(rows) != len(uids):
            raise Problem("Выборка изменилась. Повторите поиск перед перемещением.")
        result.extend(
            (r["ref"], r["From"], r["To"], r["Cc"], r["Date"], r["Subject"])
            for r in rows
        )
    return dest, result, needs_digest(client, dest, role)


def check_access(db, email, access, *, preview=False):
    row = db.execute(
        "SELECT mode,secret FROM accounts WHERE email=?", (email,)
    ).fetchone()
    if not row or accounts.revision_of(row["secret"]) != access:
        raise Problem("Подключение изменилось. Проверьте права на ящик.")
    if not preview and row["mode"] not in {"organize", "send"}:
        raise Problem("Нет разрешения на изменение почты.")


def move_guard(client, email, access, source, destination):
    def check(*, expunge=False):
        folders.allow(email, source, client)
        folders.allow(email, destination, client)
        with database() as db:
            check_access(db, email, access)

    return check


def move_uids(client, uids, dest, *, before_delete=None):
    if client.has_capability("MOVE"):
        if before_delete:
            before_delete()
        return client.move(uids, dest)
    elif client.has_capability("UIDPLUS"):
        if before_delete:
            before_delete()  # COPY is itself a write, even if deletion later stops.
        reply = client.copy(uids, dest)
        try:
            if before_delete:
                flags = client.get_flags(uids)
                if set(flags) != set(uids):
                    raise Problem(
                        "Выборка изменилась после копирования. Проверьте обе папки."
                    )
                newly_deleted = [
                    uid
                    for uid in uids
                    if rb"\deleted" not in {flag.lower() for flag in flags[uid]}
                ]
                before_delete()
            client.add_flags(uids, [r"\Deleted"], silent=True)
            if before_delete:
                try:
                    before_delete(expunge=True)
                except Exception:
                    if newly_deleted:
                        client.remove_flags(newly_deleted, [r"\Deleted"], silent=True)
                    raise
            client.uid_expunge(uids)
        except Problem:
            raise
        except (IMAP4.error, OSError, ValueError):
            raise Problem(
                "Копия уже создана. Проверьте обе папки перед повтором перемещения."
            ) from None
        return reply
    else:
        raise Problem(
            "Сервер не поддерживает MOVE или UIDPLUS для точного перемещения."
        )


def _uid_set(data, count):
    uids = []
    for part in data.split(b","):
        bounds = part.split(b":")
        if len(bounds) > 2 or not all(b.isdigit() and len(b) <= 10 for b in bounds):
            return []
        start, end = int(bounds[0]), int(bounds[-1])
        if not (1 <= min(start, end) <= max(start, end) <= 4294967295):
            return []
        if abs(end - start) + 1 > count - len(uids):
            return []
        step = 1 if start <= end else -1
        uids.extend(range(start, end + step, step))
    return uids if len(set(uids)) == count else []


def record_move(email, dest, count, reply, sources=(), *, local_category=None):
    match = re.search(
        rb"\bCOPYUID (\d{1,10}) ([\d:,]+) ([\d:,]+)\]", reply or b"", re.IGNORECASE
    )
    if not match or not (1 <= int(match[1]) <= 4294967295):
        return
    old = _uid_set(match[2], count)
    new = _uid_set(match[3], count)
    validity = int(match[1])
    if not old or not new:
        return
    refs = {r.uid: r for r in sources if r.account == email}
    with database() as db:
        db.executemany(
            "INSERT OR IGNORE INTO observed_uids VALUES(?,?,?,?,?)",
            [(email, dest, validity, u, time.time()) for u in new],
        )
        # Never guess a destination from Message-ID or the request's UID order.
        if set(refs) == set(old):
            for src, dst in zip(old, new):
                ref = refs[src]
                source = mail.tag_identity(ref.folder, ref.validity, src)
                target = mail.tag_identity(dest, validity, dst)
                if local_category:
                    db.execute(
                        "INSERT OR REPLACE INTO local_categories VALUES(?,?,?)",
                        (email, target, local_category),
                    )
                elif source != target:
                    db.execute(
                        "INSERT OR REPLACE INTO local_categories SELECT email,?,category FROM local_categories WHERE email=? AND identity=?",
                        (target, email, source),
                    )
                if source != target:
                    db.execute(
                        "DELETE FROM local_categories WHERE email=? AND identity=?",
                        (email, source),
                    )
                    old_ref = ref.model_dump_json()
                    new_ref = mail.Ref(
                        account=email, folder=dest, validity=validity, uid=dst
                    ).model_dump_json()
                    # Retain the guard for a moved draft. A job already tied to
                    # the old UID must not become sendable a second time.
                    db.execute(
                        """INSERT OR IGNORE INTO draft_origins
                           SELECT email,?,sources,CASE WHEN EXISTS(
                             SELECT 1 FROM delivery_jobs WHERE email=? AND draft_ref=?
                           ) THEN -1 ELSE protected END
                           FROM draft_origins WHERE email=? AND ref=?""",
                        (new_ref, email, old_ref, email, old_ref),
                    )
                    db.execute(
                        "UPDATE draft_appends SET ref=? WHERE email=? AND ref=?",
                        (new_ref, email, old_ref),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO local_tags SELECT email,flag,? FROM local_tags WHERE email=? AND identity=?",
                        (target, email, source),
                    )
                    db.execute(
                        "DELETE FROM local_tags WHERE email=? AND identity=?",
                        (email, source),
                    )
            return len(refs)


async def confirm_snapshot(ctx, email, dest, snapshot):
    with database() as db:
        number = db.execute(
            """INSERT INTO removal_counter VALUES(1,1)
               ON CONFLICT(id) DO UPDATE SET number=number+1 RETURNING number"""
        ).fetchone()[0]
    digest_id = f"R-{number:02d}"
    phrase = f"Удалить по дайджесту {digest_id}"
    own = {item["email"].casefold() for item in profiles()} | {email.casefold()}
    lines = [
        f"Дайджест {digest_id}. Писем к перемещению: {len(snapshot)}.",
        "```",
        f"Ящик {printable(email)} → папка {printable(dest)}",
        "Папка · UID · Корреспондент · Дата · Тема",
    ]
    for ref, sender, to, cc, date, subject in snapshot:
        peer = next(
            (
                f"{name[:80]} <{addr}>" if name else addr
                for field in (sender, to, cc)
                for name, addr in getaddresses([field])
                if addr and addr.casefold() not in own
            ),
            "Внешний корреспондент не указан",
        )
        lines.append(
            " · ".join(
                (
                    printable(ref["folder"]),
                    str(ref["uid"]),
                    printable(peer),
                    printable(date, 80),
                    printable(subject, 200),
                )
            )
        )
    lines.extend(
        ["```", "Для подтверждения введите в поле формы точную фразу:", phrase]
    )
    try:
        response = await ctx.elicit("\n".join(lines), ConfirmTrash)
    except (McpError, ValidationError) as exc:
        raise Problem(
            "Письма сохранены. Требуется ответ владельца в текстовой форме MCP."
        ) from exc
    if response.action != "accept" or response.data.confirmation != phrase:
        raise Problem(
            "Письма сохранены. Подтверждение для этого дайджеста не получено."
        )
    return digest_id


async def move(refs, folder, role, ctx, connect, *, local_category=None):
    if local_category is not None and (
        not local_category.strip()
        or not local_category.isprintable()
        or len(local_category) > 100
    ):
        raise Problem("Укажите непустую локальную категорию до 100 символов.")
    categorized = 0
    if bool(folder) == bool(role):
        raise Problem("Укажите имя папки или её роль.")
    acc = current(refs[0].account, "organize")
    access = accounts.connection_id(acc)
    groups = defaultdict(list)
    for r in {r.model_dump_json(): r for r in refs}.values():
        if r.account != acc.email:
            raise Problem("Выберите письма одного ящика.")
        groups[r.folder, r.validity].append(r)
    with connect(acc) as client:
        dest, snapshot, sensitive = inspect(client, acc, groups, folder, role)
    digest_id = (
        await confirm_snapshot(ctx, acc.email, dest, snapshot) if sensitive else None
    )
    acc = current(acc.email, "organize")
    if accounts.connection_id(acc) != access:
        raise Problem("Подключение изменилось. Повторите поиск перед перемещением.")
    with connect(acc) as client:
        if inspect(client, acc, groups, folder, role) != (dest, snapshot, sensitive):
            raise Problem("Выборка изменилась. Повторите поиск.")
        moved = []
        for subset in groups.values():
            mail.checked_folder(client, subset[0], acc, write=True)
            uids = [r.uid for r in subset]
            if set(client.get_flags(uids)) != set(uids):
                raise Problem("Выборка изменилась. Проверьте папки перед повтором.")
            if dest != subset[0].folder:
                check = move_guard(client, acc.email, access, subset[0].folder, dest)
                reply = move_uids(client, uids, dest, before_delete=check)
                mapped = record_move(
                    acc.email,
                    dest,
                    len(uids),
                    reply,
                    subset,
                    local_category=local_category,
                )
                categorized += mapped or 0
            elif local_category:
                with database() as db:
                    check_access(db, acc.email, access)
                    db.executemany(
                        "INSERT OR REPLACE INTO local_categories VALUES(?,?,?)",
                        [
                            (
                                acc.email,
                                mail.tag_identity(dest, ref.validity, ref.uid),
                                local_category,
                            )
                            for ref in subset
                        ],
                    )
                categorized += len(subset)
            moved.extend(r.model_dump() for r in subset)
    result = {"destination": dest, "uids": [r["uid"] for r in moved], "messages": moved}
    if digest_id:
        result["digest_id"] = digest_id
    if local_category:
        result.update(local_category=local_category, categorized=categorized)
        if categorized != len(moved):
            result["warning"] = (
                "Сервер не подтвердил новые UID всех писем. Для них локальная категория не установлена."
            )
    return result


def cleanup(acc, role, days, connect=mailbox, *, preview=False):
    threshold = (
        days if days is not None else {"spam": 0, "trash": 10, "drafts": 7}[role]
    )
    access = accounts.connection_id(acc)
    with connect(acc) as client:
        folder = folders.verified_role(client, role)
        if not folder:
            raise Problem(
                "Сервер не подтвердил уникальную системную роль папки. Очистка остановлена."
            )
        folders.allow(acc.email, folder, client)
        if not client.has_capability("UIDPLUS"):
            raise Problem("Точная очистка требует UIDPLUS.")
        info = client.select_folder(folder, readonly=preview)
        validity = info[b"UIDVALIDITY"]
        uids = sorted(set(mail.newest_uids(client, info[b"UIDNEXT"], ["ALL"])))
        now = time.time()
        deleted = 0
        protected = 0
        eligible = 0
        size_bytes = 0
        unknown_sizes = 0
        # UIDVALIDITY+UID is immutable; editing a stored IMAP draft creates a new UID.
        # Even INTERNALDATE may have been preserved by COPY into Trash or Drafts.
        for group in batched(uids, 100):
            folders.allow(acc.email, folder, client)
            with database() as db:
                db.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
                check_access(db, acc.email, access, preview=preview)
                rules = {
                    r["folder"]: (r["mode"], r["delimiter"])
                    for r in db.execute(
                        "SELECT * FROM folder_rules WHERE email=?", (acc.email,)
                    )
                }
                if folders.blocked(folder, rules):
                    raise Problem("Доступ к папке запрещён.")
                if not preview:
                    db.executemany(
                        "INSERT OR IGNORE INTO observed_uids VALUES(?,?,?,?,?)",
                        [(acc.email, folder, validity, uid, now) for uid in group],
                    )
                candidates = []
                for uid in group:
                    ref = mail.Ref(
                        account=acc.email, folder=folder, validity=validity, uid=uid
                    ).model_dump_json()
                    if (
                        role == "drafts"
                        and db.execute(
                            """SELECT 1 FROM delivery_jobs WHERE email=? AND draft_ref=?
                        AND state IN ('awaiting_confirmation','queued','dispatching','stopped','saving_draft','uncertain')
                        UNION ALL SELECT 1 FROM draft_origins WHERE email=? AND ref=? AND protected>0
                        UNION ALL SELECT 1 FROM revisions WHERE email=? AND folder=? AND validity=? AND uid=? AND result IS NULL
                        UNION ALL SELECT 1 FROM delivery_jobs WHERE email=? AND state='saving_draft'
                        AND json_extract(result,'$.previous_ref')=? LIMIT 1""",
                            (
                                acc.email,
                                ref,
                                acc.email,
                                ref,
                                acc.email,
                                folder,
                                validity,
                                uid,
                                acc.email,
                                ref,
                            ),
                        ).fetchone()
                    ):
                        protected += 1
                        continue
                    observed = db.execute(
                        "SELECT observed FROM observed_uids WHERE email=? AND folder=? AND validity=? AND uid=?",
                        (acc.email, folder, validity, uid),
                    ).fetchone()
                    if threshold == 0 or (
                        observed and now - observed[0] > threshold * 86400
                    ):
                        candidates.append(uid)
                if candidates and role == "drafts":
                    pending_ids = {
                        row[0]
                        for row in db.execute(
                            """SELECT json_extract(result,'$.check_drafts_for') FROM delivery_jobs
                               WHERE email=? AND state IN ('saving_draft','stopped') AND result IS NOT NULL
                               UNION ALL SELECT message_id FROM revisions WHERE email=? AND result IS NULL
                               UNION ALL SELECT message_id FROM draft_appends
                               WHERE email=? AND ref IS NULL AND sources IS NOT NULL""",
                            (acc.email, acc.email, acc.email),
                        )
                        if row[0]
                    }
                    if pending_ids:
                        headers = client.fetch(candidates, [mail.HEADER_PEEK])
                        safe = []
                        for uid in candidates:
                            if uid not in headers:
                                continue
                            values = mail.fetched_headers(headers[uid]).get_all(
                                "Message-ID", []
                            )
                            if (
                                len(values) == 1
                                and values[0]
                                and str(values[0]) not in pending_ids
                            ):
                                safe.append(uid)
                        protected += len(candidates) - len(safe)
                        candidates = safe
                eligible += len(candidates)
                if preview and candidates:
                    sizes = client.fetch(candidates, ["RFC822.SIZE"])
                    for uid in candidates:
                        size = sizes.get(uid, {}).get(b"RFC822.SIZE")
                        if size is None:
                            unknown_sizes += 1
                        else:
                            size_bytes += size
                elif candidates:
                    client.add_flags(candidates, [r"\Deleted"], silent=True)
                    client.uid_expunge(candidates)
                    deleted += len(candidates)
                    db.executemany(
                        "DELETE FROM observed_uids WHERE email=? AND folder=? AND validity=? AND uid=?",
                        [(acc.email, folder, validity, u) for u in candidates],
                    )
    return {
        "account": acc.email,
        "folder": folder,
        "role": role,
        "days": threshold,
        "observed": len(uids),
        "deleted": deleted,
        "protected": protected,
        "preview": preview,
        "eligible": eligible,
        **(
            {"size_bytes": size_bytes, "unknown_sizes": unknown_sizes}
            if preview
            else {}
        ),
    }
