"""Owner-approved routing rules. An existing client schedules and confirms each page."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime
from email.utils import getaddresses
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import delivery, feeds, folders, mail, routing
from .accounts import Problem, address, database
from .mail import Number, Ref, Short


class CalendarTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: Short
    calendar_id: Short
    deadline_rule: Short


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Short
    runner: Literal["n8n", "openclaw", "watch"]
    interval_minutes: Annotated[int, Field(ge=1, le=525600)]
    folder: Short
    phrases: Annotated[list[Short], Field(max_length=40)]
    sender: Short | None = None
    subject: Short | None = None
    disk_owner_uid: Short
    disk_folder: Short
    calendar: CalendarTarget | None = None
    include_existing: bool = False

    @model_validator(mode="after")
    def validate_scope(self):
        if self.runner == "watch" and self.calendar:
            raise ValueError(
                "Дежурный автоматически выполняет только выгрузку на Диск."
            )
        if self.sender:
            address(self.sender)
        if not all(v.strip() for v in [self.name, self.disk_owner_uid, *self.phrases]):
            raise ValueError("Не оставляйте название, владельца или фразы пустыми.")
        if self.subject and not self.subject.strip():
            raise ValueError("Укажите непустую часть темы.")
        if not self.disk_folder.startswith(("/", "disk:/")):
            raise ValueError("Укажите полный путь к папке Диска.")
        routing.path_of(self.disk_folder)
        return self


class Activation(BaseModel):
    activate: bool = Field(title="Разрешить обработку по этому правилу")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uid: Number
    start: Short | None = None
    end: Short | None = None
    skip_calendar: bool = False

    @model_validator(mode="after")
    def validate_interval(self):
        if self.skip_calendar and self.start is None and self.end is None:
            return self
        if not self.skip_calendar and self.start and self.end:
            start, end = (
                datetime.fromisoformat(self.start),
                datetime.fromisoformat(self.end),
            )
            if start.tzinfo and end.tzinfo and start < end:
                return self
        raise ValueError("Нужен интервал с часовым поясом или явный пропуск календаря.")


def _load(db, email, rule_id, *, require_active=False):
    row = db.execute(
        "SELECT * FROM routing_rules WHERE email=? AND id=?", (email, rule_id)
    ).fetchone()
    if not row:
        raise Problem("Правило этого ящика не найдено.")
    if require_active and not row["active"]:
        raise Problem("Правило приостановлено.")
    return row


def load(account, rule_id):
    with database() as db:
        return Settings.model_validate_json(
            _load(db, account.email, rule_id)["settings"]
        )


def save(client, account, settings):
    feeds.require_active(client, account, settings.folder)
    rule_id = str(uuid4())
    with database() as db:
        db.execute(
            "INSERT INTO routing_rules(email,id,settings) VALUES(?,?,?)",
            (account.email, rule_id, settings.model_dump_json()),
        )
    return {"rule_id": rule_id, "active": False, "settings": settings.model_dump()}


def status(client, account, rule_id):
    items = folders.catalog(client, account.email)
    folders.check_blocked_roots(items)
    visible = {i["folder"] for i in folders.active(items)}
    results = []
    with database() as db:
        rows = db.execute(
            "SELECT * FROM routing_rules WHERE email=? AND (? IS NULL OR id=?)",
            (account.email, rule_id, rule_id),
        )
        for row in rows:
            settings = json.loads(row["settings"])
            if settings["folder"] not in visible:
                continue
            batch = db.execute(
                """SELECT * FROM feed_batches WHERE email=? AND folder=? AND name=?""",
                (account.email, settings["folder"], "rule:" + row["id"]),
            ).fetchone()
            results.append(
                {
                    "rule_id": row["id"],
                    "active": bool(row["active"]),
                    "settings": settings,
                    "last_checked": row["last_checked"],
                    "last_success": row["last_success"],
                    "last_error": row["last_error"],
                    "receipt": batch["receipt"] if batch else None,
                    "pending_uids": json.loads(batch["expected"]) if batch else [],
                    "missing_uids": json.loads(batch["missing"]) if batch else [],
                    "steps": [
                        dict(s)
                        for s in db.execute(
                            "SELECT uid,state FROM routing_steps WHERE rule_id=? AND receipt=? ORDER BY uid",
                            (row["id"], batch["receipt"]),
                        )
                    ]
                    if batch
                    else [],
                }
            )
    return {"account": account.email, "rules": results}


def offline_status(account, rule_id):
    # Without the live catalog we cannot prove that former folders are still visible.
    with database() as db:
        rows = db.execute(
            """SELECT id AS rule_id,active,last_checked,last_success,last_error
               FROM routing_rules WHERE email=? AND (? IS NULL OR id=?)""",
            (account.email, rule_id, rule_id),
        )
        results = [dict(row) | {"active": bool(row["active"])} for row in rows]
    return {"account": account.email, "offline": True, "rules": results}


def failed_check(account, rule_id):
    with database() as db:
        db.execute(
            """UPDATE routing_rules SET last_checked=unixepoch(),last_error=?
               WHERE email=? AND id=? AND active=1""",
            ("Проверка не завершена. Повторите запуск.", account.email, rule_id),
        )


def pause(account, rule_id):
    with database() as db:
        if not db.execute(
            "UPDATE routing_rules SET active=0 WHERE email=? AND id=?",
            (account.email, rule_id),
        ).rowcount:
            raise Problem("Правило этого ящика не найдено.")
    return {"rule_id": rule_id, "active": False}


@contextmanager
def _exclusive(account, rule_id, *, activating=False):
    with database() as db:
        row = _load(db, account.email, rule_id, require_active=not activating)
    with delivery.worker_lock(rule_id, "routing") as acquired:
        if not acquired:
            raise Problem("Обработка уже выполняется. Повторите позднее.")
        yield Settings.model_validate_json(row["settings"])


def activate(client, account, rule_id):
    with _exclusive(account, rule_id, activating=True) as settings:
        folder = settings.folder
        feeds.require_active(client, account, folder)
        info = client.select_folder(folder, readonly=True)
        key = account.email, folder, "rule:" + rule_id
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO feeds VALUES (?,?,?,?,?,NULL,NULL)",
                (
                    *key,
                    info[b"UIDVALIDITY"],
                    0 if settings.include_existing else info[b"UIDNEXT"] - 1,
                ),
            )
            row = db.execute(
                "SELECT validity FROM feeds WHERE email=? AND folder=? AND name=?", key
            ).fetchone()
            if row["validity"] != info[b"UIDVALIDITY"]:
                raise Problem(
                    "UIDVALIDITY изменился. Сверьте старый пакет перед заменой правила."
                )
            db.execute("UPDATE routing_rules SET active=1 WHERE id=?", (rule_id,))
    return {
        "rule_id": rule_id,
        "active": True,
        "runner": settings.runner,
        "interval_minutes": settings.interval_minutes,
        "external_schedule_required": settings.runner != "watch",
    }


def _process(client, account, settings, ref, decision=None, check=None):
    raw = mail.raw_bytes(client, ref, account)
    msg = mail.PARSER.parsebytes(raw)
    if settings.sender:
        senders = [a.casefold() for _, a in getaddresses(msg.get_all("From", []))]
        if senders != [settings.sender.strip().casefold()]:
            return {"matched": False, "state": "filtered"}
    if settings.subject and routing.normalized(
        settings.subject
    ) not in routing.normalized(str(msg.get("Subject", ""))):
        return {"matched": False, "state": "filtered"}
    digest = hashlib.sha256(raw).hexdigest()
    deadline = None
    if decision and not decision.skip_calendar:
        routing.check_origin(client, ref, digest)
        deadline = routing.CalendarDeadline(
            account=settings.calendar.account,
            calendar_id=settings.calendar.calendar_id,
            start=decision.start,
            end=decision.end,
        )
    result = routing.route(
        msg,
        ref,
        settings.disk_owner_uid,
        settings.disk_folder,
        settings.phrases,
        check is None,
        deadline,
        digest,
        check=check,
    )
    state = "filtered"
    if result["matched"]:
        if check is None:
            state = "preview"
        elif not settings.calendar:
            state = "done"
        elif not decision:
            state = "needs_deadline"
        elif decision.skip_calendar:
            state = "calendar_skipped"
        else:
            state = "calendar_pending"
    return {**result, "state": state}


def preview(client, account, settings, limit):
    feeds.require_active(client, account, settings.folder)
    validity = client.select_folder(settings.folder, readonly=True)[b"UIDVALIDITY"]
    uids = sorted(client.search(["UNDELETED"]), reverse=True)
    items = []
    for uid in uids[:limit]:
        ref = Ref(
            account=account.email, folder=settings.folder, validity=validity, uid=uid
        )
        try:
            item = _process(client, account, settings, ref)
        except Problem as exc:
            item = {"state": "failed", "error": str(exc)}
        items.append({"ref": ref.model_dump(), **item})
    return {
        "preview": True,
        "settings": settings.model_dump(),
        "items": items,
        "truncated": len(uids) > limit,
    }


def run(client, account, rule_id, limit, receipt, decisions, *, guard=None):
    with _exclusive(account, rule_id) as settings:
        feed = "rule:" + rule_id
        choices = {item.uid: item for item in decisions}
        if decisions and (
            not receipt or not settings.calendar or len(choices) != len(decisions)
        ):
            raise Problem(
                "Для решений по календарю нужны текущий пакет и уникальные UID."
            )

        def check():
            with database() as db:
                _load(db, account.email, rule_id, require_active=True)
                if guard:
                    guard(db)
            feeds.require_active(client, account, settings.folder)

        check()
        if receipt:
            with database() as db:
                pending = db.execute(
                    "SELECT expected FROM feed_batches WHERE email=? AND name=? AND receipt=?",
                    (account.email, feed, receipt),
                ).fetchone()
            if not pending or choices.keys() - set(json.loads(pending["expected"])):
                raise Problem("Пакет изменился. Проверьте статус правила.")
            with database() as db:
                for row in db.execute(
                    """SELECT uid,decision FROM routing_steps WHERE rule_id=? AND receipt=?
                       AND (request_id IS NOT NULL OR json_extract(decision,'$.skip_calendar')=1)""",
                    (rule_id, receipt),
                ):
                    choice = choices.get(row["uid"])
                    if choice and choice != Decision.model_validate_json(
                        row["decision"]
                    ):
                        raise Problem(
                            "Решение для календаря уже сохранено. Сверьте событие и повторите прежнее решение."
                        )
        page = feeds.poll(
            client, account, settings.folder, feed, limit, settings.include_existing
        )
        items = []
        for header in page.pop("messages"):
            check()
            ref = Ref(**header["ref"])
            with database() as db:
                old = db.execute(
                    "SELECT decision,request_id FROM routing_steps WHERE rule_id=? AND receipt=? AND uid=?",
                    (rule_id, page["receipt"], ref.uid),
                ).fetchone()
            choice = choices.get(ref.uid)
            if not choice and old and old["decision"]:
                choice = Decision.model_validate_json(old["decision"])
            try:
                item = _process(client, account, settings, ref, choice, check)
            except Problem as exc:
                item = {"state": "failed", "error": str(exc)}
            check()
            request = item.get("calendar_request") or {}
            with database() as db:
                db.execute(
                    "INSERT OR REPLACE INTO routing_steps VALUES(?,?,?,?,?,?)",
                    (
                        rule_id,
                        page["receipt"],
                        ref.uid,
                        item["state"],
                        choice.model_dump_json() if choice else None,
                        request.get("request_id")
                        or (old["request_id"] if old else None),
                    ),
                )
            items.append({"ref": ref.model_dump(), **item})
        check()
        failed = bool(page["missing_uids"]) or any(
            i["state"] == "failed" for i in items
        )
        with database() as db:
            db.execute(
                """UPDATE routing_rules SET last_checked=unixepoch(),last_error=?,
                   last_success=CASE WHEN ? IS NULL THEN unixepoch() ELSE last_success END WHERE id=?""",
                (
                    "Есть необработанные письма." if failed else None,
                    page["receipt"],
                    rule_id,
                ),
            )
        return {**page, "rule_id": rule_id, "items": items}


def acknowledge(client, account, rule_id, receipt, saved, skipped, *, guard=None):
    with _exclusive(account, rule_id) as settings:
        feeds.require_active(client, account, settings.folder)

        def complete(db, required):
            if guard:
                guard(db)
            _load(db, account.email, rule_id, require_active=True)
            rows = db.execute(
                "SELECT * FROM routing_steps WHERE rule_id=? AND receipt=?",
                (rule_id, receipt),
            )
            done = set()
            requests = set()
            for row in rows:
                if row["state"] in {"filtered", "done", "calendar_skipped"}:
                    done.add(row["uid"])
                elif row["state"] == "calendar_pending" and row["uid"] in required:
                    requests.add(row["request_id"])
                    done.add(row["uid"])
            if required - done or requests != set(saved):
                raise Problem(
                    "Завершите обработку всех писем и подтвердите сохранённые события."
                )
            db.execute(
                "DELETE FROM routing_steps WHERE rule_id=? AND receipt=?",
                (rule_id, receipt),
            )
            db.execute(
                "UPDATE routing_rules SET last_success=unixepoch(),last_error=NULL WHERE id=?",
                (rule_id,),
            )

        return feeds.acknowledge(
            client,
            account,
            settings.folder,
            "rule:" + rule_id,
            receipt,
            skipped,
            completed=complete,
        )
