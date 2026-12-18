import json
import secrets

from .accounts import Problem, database
from .folders import active, allow, catalog, check_blocked_roots
from .mail import summaries


def ensure_schema(db):
    # Keep the old seven-column feeds table readable by older clients.
    db.executescript("""
        CREATE TABLE IF NOT EXISTS feed_starts(
            email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
            folder TEXT, name TEXT, attempted TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(email,folder,name));
        CREATE TABLE IF NOT EXISTS feed_batches(
            email TEXT, folder TEXT, name TEXT, receipt TEXT NOT NULL,
            expected TEXT NOT NULL, missing TEXT NOT NULL, legacy_gap INTEGER NOT NULL,
            PRIMARY KEY(email,folder,name),
            FOREIGN KEY(email,folder,name) REFERENCES feeds(email,folder,name) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS routing_rules(
            email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
            id TEXT PRIMARY KEY, settings TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0,
            last_checked INTEGER, last_success INTEGER, last_error TEXT);
        CREATE TABLE IF NOT EXISTS routing_steps(
            rule_id TEXT REFERENCES routing_rules(id) ON DELETE CASCADE,
            receipt TEXT, uid INTEGER, state TEXT NOT NULL, decision TEXT, request_id TEXT,
            PRIMARY KEY(rule_id,receipt,uid));
        CREATE TABLE IF NOT EXISTS watch_rules(
            email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
            folder TEXT NOT NULL, revision TEXT NOT NULL, settings TEXT NOT NULL,
            checked INTEGER, error TEXT, PRIMARY KEY(email,folder));
        CREATE TABLE IF NOT EXISTS watch_events(
            id TEXT PRIMARY KEY, email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
            folder TEXT NOT NULL, revision TEXT NOT NULL, settings TEXT NOT NULL,
            validity INTEGER NOT NULL, uids TEXT NOT NULL, created INTEGER NOT NULL,
            due INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending', started INTEGER,
            result TEXT);
        CREATE INDEX IF NOT EXISTS watch_due ON watch_events(state,due);
        CREATE TABLE IF NOT EXISTS watch_state(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS watch_budget(
            email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE,
            day TEXT NOT NULL, launches INTEGER NOT NULL);
    """)


def public_feed(account, name):
    if name == "ya-ma-watch:" + str(account.revision):
        raise Problem("Позиция принадлежит почтовому дежурному.")
    if name.startswith("rule:"):
        with database() as db:
            if db.execute(
                "SELECT 1 FROM routing_rules WHERE email=? AND id=?",
                (account.email, name[5:]),
            ).fetchone():
                raise Problem(
                    "Используйте инструменты запуска и подтверждения правила."
                )


def require_active(client, account, folder):
    items = catalog(client, account.email)
    check_blocked_roots(items)
    if not active(items, [folder]):
        raise Problem("Эта папка исключена из обработки по расписанию.")


def prepare(account, name, folder):
    """Persist an attempted baseline before IMAP login. Empty folder denotes a group."""
    key = account.email, folder, name
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM feeds WHERE email=? AND folder=? AND name=?", key
        ).fetchone():
            return False
        return not db.execute(
            "INSERT OR IGNORE INTO feed_starts(email,folder,name) VALUES(?,?,?)", key
        ).rowcount


def inventory(account, name, items, eligible, recovering):
    """Remember new folders and reserve every initial SELECT before the first one."""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = dict(
            db.execute(
                "SELECT folder,from_start FROM feed_inventory WHERE email=? AND name=?",
                (account.email, name),
            )
        )
        fresh = {
            i["folder"]: bool(previous)
            for i in items
            if not i.get("missing") and i["folder"] not in previous
        }
        db.executemany(
            "INSERT INTO feed_inventory VALUES(?,?,?,?)",
            [(account.email, name, folder, start) for folder, start in fresh.items()],
        )
        starts = previous | fresh
        retries = set()
        for item in eligible:
            folder = item["folder"]
            key = account.email, folder, name
            if not db.execute(
                "SELECT 1 FROM feeds WHERE email=? AND folder=? AND name=?", key
            ).fetchone():
                first = db.execute(
                    """INSERT OR IGNORE INTO feed_starts VALUES(?,?,?,COALESCE(
                       (SELECT attempted FROM feed_starts WHERE email=? AND folder='' AND name=?),
                       CURRENT_TIMESTAMP))""",
                    (*key, account.email, name),
                ).rowcount
                if not first or (recovering and not previous):
                    retries.add(folder)
        db.execute(
            "DELETE FROM feed_starts WHERE email=? AND folder='' AND name=?",
            (account.email, name),
        )
        return starts, retries


def _ids(client, start, end):
    # A reversed range or 'start:*' can include a UID below the cursor.
    if start > end:
        return []
    return sorted(client.search(["UNDELETED", "UID", f"{start}:{end}"]))


def _batch(db, key, receipt):
    return db.execute(
        "SELECT * FROM feed_batches WHERE email=? AND folder=? AND name=? AND receipt=?",
        (*key, receipt),
    ).fetchone()


def _check_validity(validity, current):
    if validity != current:
        raise Problem(
            "UIDVALIDITY папки изменился. Начните новое расписание с другим именем и проверьте период вручную."
        )


def poll(
    client,
    account,
    folder,
    name,
    limit,
    include_existing,
    *,
    recovering=False,
    scan=None,
):
    allow(account.email, folder, None if scan else client)
    info = client.select_folder(folder, readonly=True)
    validity, ceiling = info[b"UIDVALIDITY"], info[b"UIDNEXT"] - 1
    key = (account.email, folder, name)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if scan:
            scan.check(folder, validity, db)
        row = db.execute(
            "SELECT * FROM feeds WHERE email=? AND folder=? AND name=?", key
        ).fetchone()
        if not row:
            if recovering and not include_existing:
                attempt = db.execute(
                    "SELECT attempted FROM feed_starts WHERE email=? AND folder=? AND name=?",
                    key,
                ).fetchone()
                when = f" Первая попытка {attempt[0]} UTC." if attempt else ""
                raise Problem(
                    f"Не удалось установить начальную позицию.{when} После согласования "
                    "проверьте накопленные письма с include_existing=true или "
                    "выберите новое имя для наблюдения с текущего момента."
                )
            position = 0 if include_existing else ceiling
            db.execute(
                "INSERT INTO feeds VALUES (?,?,?,?,?,NULL,NULL)",
                (*key, validity, position),
            )
            start, end, receipt = position + 1, None, None
        else:
            _check_validity(row["validity"], validity)
            start, end, receipt = row["position"] + 1, row["batch_end"], row["receipt"]
        db.execute("DELETE FROM feed_starts WHERE email=? AND folder=? AND name=?", key)
        batch = _batch(db, key, receipt) if receipt else None
    visible = _ids(client, start, end if end is not None else ceiling)
    legacy_gap = False
    if batch:
        expected = json.loads(batch["expected"])
        legacy_gap = bool(batch["legacy_gap"])
    elif end is not None:
        # Old receipts have no manifest. Never silently certify gaps in their range.
        expected = visible
        legacy_gap = len(expected) != end - start + 1
    else:
        expected = visible[:limit]
    if not batch and (expected or receipt):
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if scan:
                scan.check(folder, validity, db)
            if receipt:
                current = db.execute(
                    "SELECT 1 FROM feeds WHERE email=? AND folder=? AND name=? AND receipt=?",
                    (*key, receipt),
                ).fetchone()
                changed = current and not _batch(db, key, receipt)
            else:
                end, receipt = expected[-1], secrets.token_urlsafe(20)
                changed = db.execute(
                    """UPDATE feeds SET batch_end=?,receipt=? WHERE email=? AND folder=? AND name=?
                                     AND validity=? AND position=? AND receipt IS NULL""",
                    (end, receipt, *key, validity, start - 1),
                ).rowcount
            if not changed:
                raise Problem("Другая проверка уже получила пакет. Повторите чтение.")
            # Until FETCH completes, none of these messages have been delivered.
            encoded = json.dumps(expected)
            db.execute(
                "INSERT OR REPLACE INTO feed_batches VALUES(?,?,?,?,?,?,?)",
                (*key, receipt, encoded, encoded, legacy_gap),
            )
    requested = sorted(set(expected).intersection(visible))
    messages = summaries(client, account, folder, validity, requested, scan=scan)
    missing = sorted(set(expected) - {m["ref"]["uid"] for m in messages})
    if receipt:
        with database() as db:
            if not db.execute(
                """UPDATE feed_batches SET missing=?
                   WHERE email=? AND folder=? AND name=? AND receipt=?""",
                (json.dumps(missing), *key, receipt),
            ).rowcount:
                raise Problem("Этот пакет уже подтверждён. Повторите чтение.")
    return {
        "messages": messages,
        "missing_uids": missing,
        "legacy_gap": legacy_gap,
        "validity": validity,
        "receipt": receipt,
        "has_more": bool(end is not None and end < ceiling),
        "start_after_uid": start - 1,
        "folder": folder,
        "feed": name,
    }


def acknowledge(
    client,
    account,
    folder,
    name,
    receipt,
    skip_missing_uids=(),
    confirm_legacy_gap=False,
    *,
    completed=None,
):
    """Recheck the live folder. Only the holder of this exact receipt can advance."""
    allow(account.email, folder, client)
    key = account.email, folder, name
    with database() as db:
        row = db.execute(
            "SELECT * FROM feeds WHERE email=? AND folder=? AND name=? AND receipt=?",
            (*key, receipt),
        ).fetchone()
    if not row:
        return {"advanced": False}
    info = client.select_folder(folder, readonly=True)
    _check_validity(row["validity"], info[b"UIDVALIDITY"])
    visible = set(_ids(client, row["position"] + 1, row["batch_end"]))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        batch = _batch(db, key, receipt)
        if not batch:
            return {"advanced": False, "retry_poll": True}
        expected = set(json.loads(batch["expected"]))
        missing = sorted((expected - visible).union(json.loads(batch["missing"])))
        gap = bool(batch["legacy_gap"])
        if skip_missing_uids and sorted(skip_missing_uids) != missing:
            raise Problem(
                "Список пропущенных UID изменился. Повторите проверку пакета."
            )
        if (missing and not skip_missing_uids) or (gap and not confirm_legacy_gap):
            return {"advanced": False, "missing_uids": missing, "legacy_gap": gap}
        if completed is not None:
            completed(db, expected - set(missing))
        changed = db.execute(
            """UPDATE feeds SET position=batch_end,batch_end=NULL,receipt=NULL
                             WHERE email=? AND folder=? AND name=? AND receipt=?""",
            (*key, receipt),
        ).rowcount
        db.execute(
            "DELETE FROM feed_batches WHERE email=? AND folder=? AND name=? AND receipt=?",
            (*key, receipt),
        )
    return {"advanced": bool(changed)}
