"""Mail watcher. Only an admitted non-empty event can launch a model."""

import json
import threading
import time
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import accounts, feeds, folders, mail, rules, watch_codex
from .accounts import Problem, current, database

Hour = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
clock = time.time


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["urgent", "batch", "digest", "auto", "passive"]
    chat: UUID | None = None
    separate: bool = False
    instruction: str = Field(default="", max_length=1000)
    minutes: int = Field(default=15, ge=1, le=1440)
    at: Hour = "09:00"
    quiet_from: Hour | None = None
    quiet_to: Hour | None = None
    daily_limit: int = Field(default=20, ge=1, le=200)
    routing_rule: UUID | None = None

    @model_validator(mode="after")
    def validate_settings(self):
        if bool(self.routing_rule) != (self.mode == "auto"):
            raise ValueError("Только для авторежима укажите активное правило Диска.")
        if self.separate and self.chat:
            raise ValueError("Выберите отдельное задание или один чат.")
        if self.mode in ("auto", "passive") and (self.chat or self.instruction):
            raise ValueError("В этом режиме агент не вызывается.")
        if bool(self.quiet_from) != bool(self.quiet_to) or (
            self.quiet_from and self.quiet_from == self.quiet_to
        ):
            raise ValueError("Укажите начало и конец тишины по местному времени.")
        return self

    def due(self, now):
        if self.mode == "batch":
            return now + self.minutes * 60
        if self.mode == "digest":
            hh, mm = map(int, self.at.split(":"))
            then = datetime.fromtimestamp(now).replace(
                hour=hh, minute=mm, second=0, microsecond=0
            )
            if then.timestamp() + 60 <= now:
                then += timedelta(days=1)
            return int(then.timestamp())
        return now

    def quiet(self, now):
        a, b = self.quiet_from, self.quiet_to
        if not a:
            return False
        t = datetime.fromtimestamp(now).strftime("%H:%M")
        return a <= t < b if a < b else t >= a or t < b


def _rules(db, acc):
    return {
        r["folder"]: Rule.model_validate_json(r["settings"])
        for r in db.execute(
            "SELECT * FROM watch_rules WHERE email=? AND revision=?",
            (acc.email, acc.revision),
        )
    }


def effective(settings, folder):
    base = settings.get("")
    rule = settings.get(folder, base)
    if (
        rule
        and rule.mode not in ("auto", "passive")
        and base
        and not rule.separate
        and not rule.chat
    ):
        return rule.model_copy(update={"chat": base.chat})
    return rule


def paused(db):
    return bool(
        db.execute(
            "SELECT 1 FROM watch_state WHERE key='paused' AND value=1"
        ).fetchone()
    )


def pause(value):
    with database() as db:
        db.execute(
            "INSERT OR REPLACE INTO watch_state VALUES('paused',?)", (int(value),)
        )
    return {"paused": value}


def describe(acc, folder, rule):
    with database() as db:
        settings = _rules(db, acc)
    snapshot = settings.copy()
    settings[folder or ""] = rule
    selected = effective(settings, folder or "")
    prompt = [
        f"Дежурный · {acc.email} → {folder or 'все активные папки'}",
        {
            "urgent": "Срочно",
            "batch": f"Собирать за {rule.minutes} мин.",
            "digest": f"Дайджест в {rule.at}",
            "passive": "Пропускать",
            "auto": f"Выгрузка на Диск по правилу {rule.routing_rule}",
        }[rule.mode],
    ]
    if rule.mode not in ("passive", "auto"):
        prompt += [
            f"Codex · {selected.chat or 'отдельное задание'} · до {rule.daily_limit} запусков в сутки по ящику.",
            "Codex получит заголовки и по запросу текст и сведения о вложениях. Расходуются токены. Сводки доступны локально 7 дней.",
            "Если сервер заменил папку (UIDVALIDITY), отсчёт начнётся заново с текущего момента. Пропущенный период проверьте вручную.",
        ]
        if rule.quiet_from:
            prompt.append(f"Тишина {rule.quiet_from}–{rule.quiet_to}")
        if rule.instruction:
            prompt.append("Поручение: " + rule.instruction)
        if not folder:
            prompt.append(
                "Чат наследуют папки без собственного чата или отдельного задания."
            )
    return "\n".join(prompt), snapshot


def control(action, event_id=None):
    from .watch_service import service

    if action in ("pause", "resume"):
        return pause(action == "pause")
    if action in ("retry", "dismiss"):
        if not event_id:
            raise Problem("Укажите номер задания.")
        key = str(UUID(str(event_id)))
        if action == "retry":
            with database() as db:
                event = db.execute(
                    "SELECT * FROM watch_events WHERE id=? AND state='uncertain'",
                    (key,),
                ).fetchone()
            if not event:
                raise Problem("Задание не найдено или уже изменилось.")
            acc = current(event["email"])
            if acc.revision != event["revision"]:
                raise Problem("Ящик был переподключён. Проверьте письма вручную.")
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if action == "dismiss":
                cursor = db.execute(
                    "DELETE FROM watch_events WHERE id=? AND state IN ('uncertain','review','pending')",
                    (key,),
                )
            else:
                _active(
                    db,
                    acc,
                    event["folder"],
                    Rule.model_validate_json(event["settings"]),
                )
                cursor = db.execute(
                    "UPDATE watch_events SET state='pending' WHERE id=? AND state='uncertain'",
                    (key,),
                )
            if not cursor.rowcount:
                raise Problem("Задание не найдено или уже изменилось.")
        return {"event_id": key, "action": action}
    if action == "install":
        accounts.DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    return service(action)


def _active(db, acc, folder, rule):
    row = db.execute(
        "SELECT secret FROM accounts WHERE email=?", (acc.email,)
    ).fetchone()
    if (
        not row
        or accounts.revision_of(row[0]) != acc.revision
        or folders.blocked(folder, folders.read_rules(db, acc.email))
        or paused(db)
        or effective(_rules(db, acc), folder) != rule
    ):
        raise Problem("Дежурство приостановлено или настройки изменились.")


def _source(acc):
    return "ya-ma-watch:" + acc.revision


def configure(email, folder, rule, *, revision=None, snapshot=None):
    from .server import mailbox

    acc = current(email)
    if revision is not None and acc.revision != revision:
        raise Problem("Ящик переподключён. Повторите настройку.")
    if rule.mode == "auto" and not folder:
        raise Problem("Для автоматизации укажите ровно одну папку.")
    with database() as db:
        previous = _rules(db, acc)
    if snapshot is not None and previous != snapshot:
        raise Problem("Настройки изменились. Повторите подтверждение.")
    baseline = []
    inventory = []
    feed = _source(acc)
    if rule.mode != "passive":
        with mailbox(acc) as client:
            items = folders.catalog(client, acc.email)
            folders.check_blocked_roots(items)
            eligible = folders.active(items, [folder] if folder else None)
            if not eligible:
                raise Problem("Нет разрешённых папок для дежурства.")
            if rule.mode == "auto":
                with database() as db:
                    row = rules._load(
                        db, acc.email, str(rule.routing_rule), require_active=True
                    )
                    cfg = rules.Settings.model_validate_json(row["settings"])
                    if cfg.folder != folder or cfg.calendar or cfg.runner != "watch":
                        raise Problem(
                            "Выберите активное правило Диска для этой папки с исполнителем watch без календаря."
                        )
            else:
                inventory = [
                    (acc.email, feed, i["folder"], 0)
                    for i in items
                    if not i.get("missing")
                ]
                for item in eligible:
                    name = item["folder"]
                    if not folder and name in previous:
                        continue
                    info = client.select_folder(name, readonly=True)
                    baseline.append((name, info[b"UIDVALIDITY"], info[b"UIDNEXT"] - 1))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT secret FROM accounts WHERE email=?", (acc.email,)
        ).fetchone()
        if not row or accounts.revision_of(row[0]) != acc.revision:
            raise Problem("Ящик переподключён. Повторите настройку.")
        if previous != _rules(db, acc):
            raise Problem("Изменились настройки дежурного. Начните заново.")
        db.executemany(
            "INSERT OR IGNORE INTO feed_inventory VALUES(?,?,?,?)", inventory
        )
        for name, validity, position in baseline:
            key = acc.email, name, feed
            old = db.execute(
                """SELECT validity,expected FROM feeds LEFT JOIN feed_batches
                USING(email,folder,name) WHERE email=? AND folder=? AND name=?""",
                key,
            ).fetchone()
            before = effective(previous, name)
            if (
                old
                and old["validity"] == validity
                and before
                and before.mode not in ("passive", "auto")
            ):
                continue
            if old and old["expected"]:
                _review(
                    db,
                    acc,
                    name,
                    before or rule,
                    old["validity"],
                    json.loads(old["expected"]),
                )
            # Replacement only after explicit reactivation or a changed validity.
            db.execute(
                "INSERT OR REPLACE INTO feeds VALUES(?,?,?,?,?,NULL,NULL)",
                (*key, validity, position),
            )
        db.execute(
            """INSERT OR REPLACE INTO watch_rules(email,folder,revision,settings)
                   VALUES(?,?,?,?)""",
            (acc.email, folder or "", acc.revision, rule.model_dump_json()),
        )
        # Old approvals cannot be transferred to a new chat or instruction.
        settings = _rules(db, acc)
        for event in db.execute(
            "SELECT * FROM watch_events WHERE email=? AND state='pending'", (acc.email,)
        ).fetchall():
            if effective(settings, event["folder"]) != Rule.model_validate_json(
                event["settings"]
            ):
                db.execute(
                    "UPDATE watch_events SET state='review' WHERE id=?", (event["id"],)
                )
    return {"account": acc.email, "folder": folder, "mode": rule.mode}


def enqueue(db, acc, folder, rule, validity, uids):
    _active(db, acc, folder, rule)
    if not uids:
        return
    now = int(clock())
    settings = rule.model_dump_json()
    row = db.execute(
        """SELECT id,uids FROM watch_events WHERE email=? AND folder=? AND
        revision=? AND settings=? AND validity=? AND state='pending'
        ORDER BY created DESC LIMIT 1""",
        (acc.email, folder, acc.revision, settings, validity),
    ).fetchone()
    if row and len(json.loads(row["uids"])) + len(uids) <= 100:
        db.execute(
            "UPDATE watch_events SET uids=? WHERE id=?",
            (json.dumps(sorted(set(json.loads(row["uids"])) | uids)), row["id"]),
        )
        return
    db.execute(
        """INSERT INTO watch_events(id,email,folder,revision,settings,validity,uids,created,due)
                VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            str(uuid4()),
            acc.email,
            folder,
            acc.revision,
            settings,
            validity,
            json.dumps(sorted(uids)),
            now,
            rule.due(now),
        ),
    )


def _review(db, acc, folder, rule, validity, uids):
    now = int(clock())
    db.execute(
        """INSERT INTO watch_events(id,email,folder,revision,settings,validity,uids,created,due,state)
        VALUES(?,?,?,?,?,?,?,?,?,'review')""",
        (
            str(uuid4()),
            acc.email,
            folder,
            acc.revision,
            rule.model_dump_json(),
            validity,
            json.dumps(sorted(uids)),
            now,
            now,
        ),
    )


def _scan_folder(client, acc, folder, rule, new):
    with database() as db:
        _active(db, acc, folder, rule)
    if rule.mode == "auto":
        key = str(rule.routing_rule)
        cfg = rules.load(acc, key)
        if cfg.calendar or cfg.folder != folder or cfg.runner != "watch":
            raise Problem("Изменилось правило Диска.")

        def guard(db):
            _active(db, acc, folder, rule)

        with database() as db:
            last = rules._load(db, acc.email, key, require_active=True)["last_checked"]
        if last and last + 60 * cfg.interval_minutes > clock():
            return
        page = rules.run(client, acc, key, 25, None, [], guard=guard)
        if (
            page["receipt"]
            and not rules.acknowledge(
                client, acc, key, page["receipt"], [], [], guard=guard
            )["advanced"]
        ):
            raise Problem("Требуется проверка выгрузки.")
        return
    feed = _source(acc)
    page = feeds.poll(client, acc, folder, feed, 50, new)
    if page["receipt"]:
        feeds.require_active(client, acc, folder)
        result = feeds.acknowledge(
            client,
            acc,
            folder,
            feed,
            page["receipt"],
            completed=lambda db, uids: enqueue(
                db, acc, folder, rule, page["validity"], uids
            ),
        )
        if result.get("missing_uids") and not result["legacy_gap"]:
            missing = result["missing_uids"]

            def reconcile(db, uids):
                enqueue(db, acc, folder, rule, page["validity"], uids)
                _review(db, acc, folder, rule, page["validity"], missing)

            result = feeds.acknowledge(
                client, acc, folder, feed, page["receipt"], missing, completed=reconcile
            )
        if not result["advanced"]:
            raise Problem("Проверьте пропуски в папке.")


def idle(client, timeout):
    if not client.has_capability("IDLE"):
        return False
    client.idle()
    try:
        return any(
            len(r) > 1 and r[1] == b"EXISTS" for r in client.idle_check(timeout=timeout)
        )
    finally:
        client.idle_done()


def _record(email, error):
    with database() as db:
        db.execute(
            "UPDATE watch_rules SET checked=?,error=? WHERE email=?",
            (int(clock()), error, email),
        )


def scan(email, wait=0):
    from .server import mailbox

    acc = current(email)
    with database() as db:
        settings = _rules(db, acc)
        if paused(db) or not any(r.mode != "passive" for r in settings.values()):
            return False
    with mailbox(acc) as client:
        items = folders.catalog(client, email)
        folders.check_blocked_roots(items)
        eligible = folders.active(items)
        with database() as db:
            known = {
                r[0]
                for r in db.execute(
                    "SELECT folder FROM feed_inventory WHERE email=? AND name=?",
                    (email, _source(acc)),
                )
            }
            db.executemany(
                "INSERT OR IGNORE INTO feed_inventory VALUES(?,?,?,?)",
                [
                    (email, _source(acc), i["folder"], 0)
                    for i in items
                    if i["mode"] not in ("normal", "priority")
                ],
            )
        failed = bool(
            {f for f, r in settings.items() if f and r.mode != "passive"}
            - {i["folder"] for i in eligible}
        )
        urgent = []
        token = mail.READ_ONLY.set(True)
        try:
            for item in eligible:
                name = item["folder"]
                rule = effective(settings, name)
                if not rule or rule.mode == "passive":
                    continue
                try:
                    # All existing folders were baselined on enable. A new
                    # server-side sorting folder must include its first delivery.
                    _scan_folder(client, acc, name, rule, name not in known)
                    if rule.mode == "urgent":
                        urgent.append(name)
                except Exception:  # noqa: BLE001 - isolate folder failures and suppress server text
                    failed = True
        finally:
            mail.READ_ONLY.reset(token)
        _record(
            email, "Проверьте доступ, папки и позиции дежурного." if failed else None
        )
        if wait and urgent and client.has_capability("IDLE"):
            folder = "INBOX" if "INBOX" in urgent else urgent[0]
            feeds.require_active(client, acc, folder)
            client.select_folder(folder, readonly=True)
            return idle(client, wait)
    return False


def _check(row, acc, client, *, reconcile=False):
    if row["revision"] != acc.revision:
        raise Problem("Ящик переподключён.")
    feeds.require_active(client, acc, row["folder"])
    info = client.select_folder(row["folder"], readonly=True)
    uids = json.loads(row["uids"])
    flags = client.get_flags(uids) if info[b"UIDVALIDITY"] == row["validity"] else {}
    live = [
        u
        for u in uids
        if u in flags and all(f.lower() != rb"\deleted" for f in flags[u])
    ]
    accounts.connection_id(acc)
    if live != uids:
        if not reconcile:
            raise Problem("Письма были перемещены или удалены.")
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            rule = Rule.model_validate_json(row["settings"])
            _active(db, acc, row["folder"], rule)
            if not db.execute(
                "UPDATE watch_events SET state=?,uids=? WHERE id=? AND state='pending' AND uids=?",
                (
                    "pending" if live else "review",
                    json.dumps(live or uids),
                    row["id"],
                    row["uids"],
                ),
            ).rowcount:
                return []
            if live:
                _review(
                    db, acc, row["folder"], rule, row["validity"], set(uids) - set(live)
                )
    return live


def event_data(event_id, uid=None, *, metadata=False):
    """Private read scope of a single running Codex job."""
    from .server import mailbox

    with database() as db:
        row = db.execute(
            "SELECT * FROM watch_events WHERE id=? AND state IN ('running','read')",
            (event_id,),
        ).fetchone()
    if not row:
        raise Problem("Нет активного задания.")
    acc = current(row["email"])
    with database() as db:
        _active(db, acc, row["folder"], Rule.model_validate_json(row["settings"]))
    with mailbox(acc) as client:
        uids = _check(row, acc, client)
        token = mail.READ_ONLY.set(True)
        try:
            if uid is None:
                reader = mail.metadata_rows if metadata else mail.summaries
                result = reader(client, acc, row["folder"], row["validity"], uids)
                if len(result) != len(uids):
                    raise Problem("Состав пакета изменился.")
            else:
                if uid not in uids:
                    raise Problem("Письмо вне задания.")
                ref = mail.Ref(
                    account=acc.email,
                    folder=row["folder"],
                    validity=row["validity"],
                    uid=uid,
                )
                result = [mail.read(client, acc, ref, 0, 12000, compact=True)]
            _check(row, acc, client)
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                _active(
                    db, acc, row["folder"], Rule.model_validate_json(row["settings"])
                )
                if not db.execute(
                    """UPDATE watch_events SET state=CASE WHEN ? THEN 'read' ELSE state END
                    WHERE id=? AND state IN ('running','read')""",
                    (uid is None, event_id),
                ).rowcount:
                    raise Problem("Задание закрыто.")
            return result
        finally:
            mail.READ_ONLY.reset(token)


def _budget(db, email, now):
    today = datetime.fromtimestamp(now).date().isoformat()
    usage = db.execute(
        "SELECT launches FROM watch_budget WHERE email=? AND day=?", (email, today)
    ).fetchone()
    return 0 if not usage else usage[0]


def _attempt(row):
    from .server import mailbox

    rule = Rule.model_validate_json(row["settings"])
    now = int(clock())
    acc = current(row["email"])
    with database() as db:
        if acc.revision != row["revision"]:
            db.execute(
                "UPDATE watch_events SET state='review' WHERE id=? AND state='pending'",
                (row["id"],),
            )
            return
        _active(db, acc, row["folder"], rule)
        if rule.quiet(now) or _budget(db, acc.email, now) >= rule.daily_limit:
            return
    with mailbox(acc) as client:
        uids = _check(row, acc, client, reconcile=True)
    if not uids:
        return
    prepared = watch_codex.ready(rule)
    if not prepared:
        _later(row)
        return
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        _active(db, acc, row["folder"], rule)
        now = int(clock())
        used = _budget(db, acc.email, now)
        if used >= rule.daily_limit or rule.quiet(now):
            return
        if not db.execute(
            "UPDATE watch_events SET state='running',started=? WHERE id=? AND state='pending' AND uids=?",
            (now, row["id"], json.dumps(uids)),
        ).rowcount:
            return
        db.execute(
            "INSERT OR REPLACE INTO watch_budget VALUES(?,?,?)",
            (acc.email, datetime.fromtimestamp(now).date().isoformat(), used + 1),
        )
    try:
        output = watch_codex.run(row["id"], rule, prepared)
    except Exception:  # noqa: BLE001 - unknown launch outcome
        # Never repeat a possibly billable call without the owner's decision.
        output = None
    with database() as db:
        if (
            not output
            or not db.execute(
                "UPDATE watch_events SET state='done',result=? WHERE id=? AND state='read'",
                (output, row["id"]),
            ).rowcount
        ):
            db.execute(
                "UPDATE watch_events SET state='uncertain' WHERE id=?", (row["id"],)
            )


def _later(row):
    with database() as db:
        db.execute(
            "UPDATE watch_events SET due=? WHERE id=? AND state='pending'",
            (int(clock()) + 60, row["id"]),
        )


def dispatch():
    now = int(clock())
    with database() as db:
        db.execute(
            "DELETE FROM watch_events WHERE state='done' AND started<?",
            (now - 7 * 86400,),
        )
        if paused(db):
            return
        rows = db.execute(
            "SELECT * FROM watch_events WHERE state='pending' AND due<=? ORDER BY due",
            (now,),
        ).fetchall()
    for row in rows:
        try:
            _attempt(row)
        except Exception:  # noqa: BLE001 - never expose upstream messages
            _later(row)
            _record(row["email"], "Проверьте доступ к письмам и доступность Codex.")


def _emails():
    with database() as db:
        if paused(db):
            return []
        return sorted(
            {
                r["email"]
                for r in db.execute(
                    """SELECT email,secret,revision,settings FROM accounts JOIN watch_rules USING(email)"""
                )
                if accounts.revision_of(r["secret"]) == r["revision"]
                and Rule.model_validate_json(r["settings"]).mode != "passive"
            }
        )


def _poll(email, wait=0):
    try:
        return scan(email, wait)
    except Exception:  # noqa: BLE001 - isolate accounts
        _record(email, "Не удалось проверить ящик. Проверьте подключение и хранилище.")
        return False


def tick():
    for email in _emails():
        _poll(email)
    dispatch()


def status():
    with database() as connection:
        is_paused = paused(connection)
    try:
        with FileLock(accounts.DATA / "mail-watch.lock", timeout=0):
            running = False
    except Timeout:
        running = True
    with database() as db:
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT email,folder,settings,checked,error,revision,secret FROM watch_rules JOIN accounts USING(email)"
            )
        ]
        for row in rows:
            row["reconnect_required"] = accounts.revision_of(
                row.pop("secret")
            ) != row.pop("revision")
            row["settings"] = json.loads(row["settings"])
        counts = dict(
            db.execute("SELECT state,count(*) FROM watch_events GROUP BY state")
        )
        needs = [
            dict(r)
            for r in db.execute(
                "SELECT id,email,folder,state FROM watch_events WHERE state IN ('uncertain','review')"
            )
        ]
        return {
            "running": running,
            "paused": is_paused,
            "rules": rows,
            "errors": [
                r["email"] for r in rows if r["error"] or r["reconnect_required"]
            ],
            "pending": counts.get("pending", 0),
            "uncertain": counts.get("uncertain", 0),
            "attention": needs,
        }


def results(email):
    from .server import mailbox

    acc = current(email)
    with database() as db:
        rows = db.execute(
            """SELECT * FROM watch_events WHERE email=? AND revision=?
            AND state='done' AND started>=? ORDER BY started DESC LIMIT 20""",
            (acc.email, acc.revision, int(clock()) - 7 * 86400),
        ).fetchall()
    out = []
    if rows:
        with mailbox(acc) as client:
            for row in rows:
                try:
                    _check(row, acc, client)
                except Problem:
                    continue
                out.append({k: row[k] for k in ("folder", "started", "result", "id")})
    return out


def _serve():
    # A slow account or one IDLE socket must not stall another account.
    workers = {}

    def observe(email):
        while email in _emails():
            start = time.monotonic()
            wake = _poll(email, 55)
            time.sleep(max(1, (1 if wake else 60) - (time.monotonic() - start)))

    while True:
        for email in _emails():
            if email not in workers or not workers[email].is_alive():
                workers[email] = threading.Thread(
                    target=observe, args=(email,), daemon=True
                )
                workers[email].start()
        dispatch()
        time.sleep(5)


def run(once=False):
    from .watch_service import prepare_path

    prepare_path()
    accounts.DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = FileLock(accounts.DATA / "mail-watch.lock", timeout=0)
    try:
        lock.acquire()
    except Timeout:
        raise Problem("Почтовый дежурный уже работает.") from None
    try:
        with database() as db:
            db.execute(
                "UPDATE watch_events SET state='uncertain' WHERE state IN ('running','read')"
            )
        if once:
            tick()
        else:
            _serve()
    finally:
        lock.release()
    return status()
