"""Conversation headers, follow-up candidates and opt-in samples from verified Sent."""

import re
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import batched, islice

from . import accounts, folders, knowledge, mail
from .accounts import Problem, database
from .mail import Ref

SUMMARY = "BODY.PEEK[HEADER.FIELDS (DATE FROM TO CC REPLY-TO SUBJECT MESSAGE-ID REFERENCES IN-REPLY-TO LIST-ID LIST-UNSUBSCRIBE AUTO-SUBMITTED PRECEDENCE)]"


def automated(msg):
    return (
        msg.get("List-Id") is not None
        or msg.get("List-Unsubscribe") is not None
        or str(msg.get("Auto-Submitted", "no")).casefold() != "no"
        or str(msg.get("Precedence", "")).casefold() in {"bulk", "list", "junk"}
        or bool(
            re.search(
                r"\b(?:no[-_.]?reply|mailer-daemon|do[-_.]?not[-_.]?reply)@",
                str(msg.get("From", "")),
                re.IGNORECASE,
            )
        )
    )


def stamp(row, msg):
    try:
        dt = row.get(b"INTERNALDATE") or parsedate_to_datetime(str(msg.get("Date", "")))
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def verified_sent(catalog):
    candidates = [
        item for item in catalog if any(r.lower() == r"\sent" for r in item["roles"])
    ]
    if len(candidates) == 1:
        item = candidates[0]
        if item["selectable"] and system_roles(item) == {r"\sent"}:
            return item["folder"]
    return None


def identifiers(msg):
    return re.findall(
        r"<[^<>\s]+>",
        " ".join(
            str(value)
            for key in ("Message-ID", "In-Reply-To", "References")
            for value in msg.get_all(key, [])
        ),
    )


def recheck(client, account, connection, names):
    for name in names:
        folders.allow(account.email, name, client)
    if accounts.connection_id(account) != connection:
        raise Problem("Подключение изменилось. Повторите поиск.")


def system_roles(item):
    roles = {r.lower() for r in item["roles"]} & folders.SYSTEM_ROLES
    fallback = folders.SYSTEM_ROOTS.get(item["folder"].casefold())
    if not roles and fallback:
        roles.add(fallback)
    return roles


def search_folders(catalog, include_archive):
    return [
        i["folder"]
        for i in catalog
        if i["selectable"]
        and i["mode"] != "blocked"
        and (
            i["mode"] in {"priority", "normal"}
            or (include_archive and system_roles(i) == {r"\archive"})
        )
    ]


def scope(client, account, roots, folder, include_sent, include_archive):
    catalog = folders.catalog(client, account.email)
    folders.check_blocked_roots(catalog)
    sent = verified_sent(catalog)
    selected, excluded = [], []
    for item in catalog:
        name = item["folder"]
        roles = system_roles(item)
        if name == sent:
            roles.add(r"\sent")
        explicit = name == folder if folder else name in roots
        permitted = item["selectable"] and item["mode"] != "blocked"
        ordinary = not roles and item["mode"] in {"priority", "normal"}
        consent = (include_sent and name == sent and roles <= {r"\sent"}) or (
            include_archive and roles == {r"\archive"}
        )
        if permitted and (explicit or consent or (not folder and ordinary)):
            selected.append(name)
        elif not roles or roles & {r"\sent", r"\archive"}:
            excluded.append(name)
    if (folder and folder not in selected) or (
        not folder and not roots.issubset(selected)
    ):
        raise Problem("Выбранная папка недоступна.")
    return selected, excluded, sent


def component(links, seeds):
    seen = set(seeds)
    pending = list(seen)
    while pending:
        more = links.get(pending.pop(), set()) - seen
        pending.extend(more)
        seen.update(more)
    return seen


def connect(links, keys):
    for key in keys[1:]:
        links.setdefault(keys[0], set()).add(key)
        links.setdefault(key, set()).add(keys[0])


def chronology(client, account, selected, sent, wanted):
    # Internal date, sender direction and UID are immutable within a UIDVALIDITY.
    # Only request the full headers of the page and the two latest messages.
    ordered = []
    for name in selected:
        ids = sorted((v, u) for f, v, u in wanted if f == name)
        if not ids:
            continue
        validity = ids[0][0]
        key = (account.email, name, validity)
        anchor = Ref(
            account=account.email, folder=name, validity=validity, uid=ids[0][1]
        )
        mail.checked_folder(client, anchor, account)
        for group in batched([uid for _, uid in ids], 500):
            slots = ",".join("?" for _ in group)
            with database() as db:
                meta = {
                    uid: (ts, owner)
                    for uid, ts, owner in db.execute(
                        f"SELECT uid,stamp,owner FROM thread_order WHERE email=? AND folder=? AND validity=? AND uid IN ({slots})",
                        (*key, *group),
                    )
                }
            for missing in batched([u for u in group if u not in meta], 100):
                folders.allow(account.email, name, client)
                rows = client.fetch(
                    missing, ["BODY.PEEK[HEADER.FIELDS (DATE FROM)]", "INTERNALDATE"]
                )
                fresh = []
                for uid in missing:
                    if uid not in rows:
                        raise Problem("Состав цепочки изменился. Начните чтение снова.")
                    msg = mail.fetched_headers(rows[uid])
                    origin = [a for a, _ in knowledge.addresses(msg, ("From",))]
                    ts = stamp(rows[uid], msg)
                    owner = int(origin == [account.email]) if len(origin) == 1 else -1
                    fresh.append((*key, uid, ts, owner))
                    meta[uid] = ts, owner
                folders.allow(account.email, name, client)
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    accounts.connection_id(account)
                    db.executemany(
                        "INSERT OR IGNORE INTO thread_order VALUES(?,?,?,?,?,?)", fresh
                    )
            for uid, (ts, owner) in meta.items():
                direction = (
                    "sent"
                    if name == sent and owner == 1
                    else "incoming"
                    if name != sent and owner == 0
                    else None
                )
                ordered.append((ts, (name, validity, uid), direction))
    return sorted(ordered)


def load_page(client, account, selected, required):
    result = {}
    for name in selected:
        ids = sorted((v, u) for f, v, u in required if f == name)
        for group in batched(ids, 100):
            validity = group[0][0]
            anchor = Ref(
                account=account.email, folder=name, validity=validity, uid=group[0][1]
            )
            mail.checked_folder(client, anchor, account)
            rows = client.fetch(
                [uid for _, uid in group], [mail.HEADER_PEEK, "FLAGS", "RFC822.SIZE"]
            )
            for _, uid in group:
                if uid not in rows or rb"\Deleted" in rows[uid].get(b"FLAGS", ()):
                    raise Problem("Состав цепочки изменился. Начните чтение снова.")
                result[name, validity, uid] = mail.summary(
                    anchor.model_copy(update={"uid": uid}),
                    rows[uid],
                    mail.fetched_headers(rows[uid]),
                )
    mail.attach_local_labels(account.email, list(result.values()))
    return result


def threads(
    client, account, refs, folder, limit, include_sent, include_archive, after=None
):
    connection = accounts.connection_id(account)
    # An explicitly selected root in a skipped folder only extends that
    # conversation. Never use it to widen the scope of the other roots.
    names, excluded, sent = scope(
        client, account, set(), folder, include_sent, include_archive
    )
    batches = {}
    for i, ref in enumerate(refs):
        if ref.account != account.email:
            raise Problem("Выберите цепочки одного ящика.")
        folders.allow(account.email, ref.folder, client)
        extra = ref.folder if not folder and ref.folder not in names else None
        batches.setdefault(extra, []).append(i)
    results = [None] * len(refs)
    for extra, indices in batches.items():
        selection = (
            (names, excluded, sent)
            if extra is None
            else scope(client, account, {extra}, None, include_sent, include_archive)
        )
        pages = _thread_pages(
            client, account, [refs[i] for i in indices], selection, limit, after
        )
        for i, page in zip(indices, pages):
            results[i] = page
    recheck(
        client,
        account,
        connection,
        {f for page in results for f in page["folders"]} | {r.folder for r in refs},
    )
    return results


def _thread_pages(client, account, refs, selection, limit, after):
    selected, excluded, sent = selection
    seeds = []
    for ref in refs:
        msg = mail.reply_source(client, ref, account)
        seeds.append(set(map(mail.header_hash, identifiers(msg))))
    links, locations = {}, {}
    remaining, budget = 0, 2 * mail.THREAD_BATCH
    for name in selected:
        folders.allow(account.email, name, client)
        info = client.select_folder(name, readonly=True)
        validity = info[b"UIDVALIDITY"]
        if any(r.folder == name and r.validity != validity for r in refs):
            raise Problem("Папка изменилась. Повторите поиск.")
        uids = list(mail.newest_uids(client, info[b"UIDNEXT"], ["UNDELETED"]))
        cached, indexed, left = mail.indexed_headers(
            client, account, name, validity, uids, budget
        )
        remaining += left
        budget -= indexed
        for uid, hashes in cached.items():
            keys = [k for k in hashes.split() if k != "-"]
            if keys:
                connect(links, keys)
                locations[(name, validity, uid)] = keys[0]

    groups = [component(links, keys) for keys in seeds]
    needed = set().union(*groups)
    wanted = {key for key, mid in locations.items() if mid in needed}
    for ref in refs:
        if ref.folder in selected:
            wanted.add((ref.folder, ref.validity, ref.uid))
    ordered = chronology(client, account, selected, sent, wanted)
    required = set()
    results = []
    for ref, group in zip(refs, groups):
        matches = [
            row
            for row in ordered
            if locations.get(row[1]) in group
            or row[1] == (ref.folder, ref.validity, ref.uid)
        ]
        start = 0
        if after:
            start = next(
                (
                    i + 1
                    for i, row in enumerate(matches)
                    if after.account == account.email
                    and row[1] == (after.folder, after.validity, after.uid)
                ),
                None,
            )
            if start is None or remaining or start == len(matches):
                raise Problem("Указатель цепочки устарел. Начните чтение сначала.")
        page = [row[1] for row in matches[start : start + limit]]
        last = {
            f"last_{kind}": next(
                (row[1] for row in reversed(matches) if row[2] == kind), None
            )
            for kind in ("sent", "incoming")
        }
        required.update(page)
        required.update(value for value in last.values() if value is not None)
        more = start + limit < len(matches)
        results.append(
            {
                "root": ref.model_dump(),
                "messages": page,
                "folders": selected,
                "excluded_folders": excluded,
                "remaining_headers": remaining,
                "index_complete": not remaining,
                "history_complete": bool(
                    group
                    and not remaining
                    and not excluded
                    and sent in selected
                    and all(row[2] is not None for row in matches)
                ),
                "truncated": bool(more or remaining),
                "next_after": page[-1] if more and not remaining else None,
                **last,
            }
        )
    items = load_page(client, account, selected, required)
    for result in results:
        result["messages"] = [items[key] for key in result["messages"]]
        if result["next_after"]:
            result["next_after"] = items[result["next_after"]]["ref"]
        for key in ("last_incoming", "last_sent"):
            result[key] = items.get(result[key])
    return results


def digest(client, account, include_sent, include_archive, days):
    connection = accounts.connection_id(account)
    names, excluded, sent = scope(
        client, account, set(), None, include_sent, include_archive
    )
    complete = True
    links, messages = {}, []
    uncertain = set()
    # This is a bounded review of recent mail. Never infer a reply from \Seen.
    for name in names:
        folders.allow(account.email, name, client)
        info = client.select_folder(name, readonly=True)
        uids = list(
            islice(
                mail.newest_uids(
                    client,
                    info[b"UIDNEXT"],
                    ["UNDELETED", "SINCE", date.today() - timedelta(days=days)],
                ),
                501,
            )
        )
        if len(uids) > 500:
            complete = False
        for group in batched(uids[:500], 100):
            folders.allow(account.email, name, client)
            rows = client.fetch(group, [SUMMARY, "INTERNALDATE", "FLAGS"])
            if len(rows) != len(group):
                complete = False
            for uid in group:
                row = rows.get(uid)
                if not row or rb"\Deleted" in row.get(b"FLAGS", ()):
                    complete = False
                    continue
                msg = mail.fetched_headers(row)
                if automated(msg):
                    continue
                senders = [a for a, _ in knowledge.addresses(msg, ("From",))]
                keys = identifiers(msg)
                connect(links, keys)
                owner = senders == [account.email]
                if len(senders) != 1 or (name == sent) != owner:
                    # Sent can contain aliases and imported messages. Keep the
                    # link, but never infer who owes a reply from that sender.
                    uncertain.update(keys)
                    continue
                ref = Ref(
                    account=account.email,
                    folder=name,
                    validity=info[b"UIDVALIDITY"],
                    uid=uid,
                )
                messages.append(
                    (
                        stamp(row, msg),
                        keys,
                        owner,
                        msg,
                        ref,
                        rb"\Flagged" in row.get(b"FLAGS", ()),
                    )
                )
    recheck(client, account, connection, names)
    history = complete and not excluded and sent in names and "INBOX" in names
    items, known = [], set()
    now = datetime.now(UTC).timestamp()
    for ts, keys, owner, msg, ref, starred in sorted(
        messages, key=lambda m: m[0], reverse=True
    ):
        if known.intersection(keys):
            continue
        group = component(links, keys)
        known.update(group)
        items.append(
            {
                "ref": ref.model_dump(),
                "subject": str(msg.get("Subject", ""))[:300],
                "correspondent": str(msg.get("To" if owner else "From", ""))[:300],
                "action": ("waiting" if owner else "reply")
                if history and keys and ts and group.isdisjoint(uncertain)
                else "check",
                "date": str(msg.get("Date", "")),
                "starred": starred,
                "days_since": max(0, int((now - ts) // 86400)) if ts else None,
            }
        )
    items.sort(key=lambda i: (not i["starred"], -(i["days_since"] or 0)))
    return {
        "items": items[:5],
        "candidates": len(items),
        "folders": names,
        "days": days,
        "history_complete": history and not uncertain,
        "scope_complete": complete,
        "excluded_folders": excluded,
    }


def examples(client, account, limit):
    connection = accounts.connection_id(account)
    sent = verified_sent(folders.catalog(client, account.email))
    if not sent:
        raise Problem("Нужна однозначно определённая папка Отправленных.")
    folders.allow(account.email, sent, client)
    info = client.select_folder(sent, readonly=True)
    samples = []
    recent = list(islice(mail.newest_uids(client, info[b"UIDNEXT"], ["UNDELETED"]), 40))
    rows = client.fetch(recent, [SUMMARY, "RFC822.SIZE"]) if recent else {}
    for uid in recent:
        row = rows.get(uid)
        if not row or not 0 < (row.get(b"RFC822.SIZE") or 0) <= 512 * 1024:
            continue
        msg = mail.fetched_headers(row)
        if automated(msg) or [a for a, _ in knowledge.addresses(msg, ("From",))] != [
            account.email
        ]:
            continue
        if re.search(
            r"^(?:(?:re|ответ):\s*)*(?:fwd?|пересылка|пересланное|автоответ|auto(?:matic)? reply)\b",
            str(msg.get("Subject", "")),
            re.IGNORECASE,
        ):
            continue
        ref = Ref(
            account=account.email, folder=sent, validity=info[b"UIDVALIDITY"], uid=uid
        )
        original = mail.raw_message(client, ref, account)
        text, mime = mail.body(original)
        if mime != "text/plain" or re.search(
            r"(?im)^\s*-*\s*(?:begin forwarded|forwarded message|пересылаемое сообщение|пересланное сообщение)",
            text,
        ):
            continue
        cut = re.split(
            r"(?im)^[ \t]*(?:>|--[ \t]*$|--\s*\r?$|-{2,}.*(?:original message|исходное сообщение)|(?:from|от):|.*(?:wrote|написал[аи]?):\s*$|с уважением\b|sent from\b|отправлено с\b)",
            text,
            maxsplit=1,
        )
        clean = cut[0].strip()[:800]
        if clean:
            samples.append({"ref": ref.model_dump(), "text": clean})
        if len(samples) == limit:
            break
    recheck(client, account, connection, [sent])
    return {"examples": samples}
