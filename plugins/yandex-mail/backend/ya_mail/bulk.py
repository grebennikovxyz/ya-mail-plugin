"""Freeze exact UID sets for resumable owner-approved label operations."""

import json
import secrets
import time
from collections import Counter
from itertools import islice
from uuid import UUID

from filelock import FileLock, Timeout
from pydantic import BaseModel, Field

from . import accounts, folders, mail
from .accounts import Problem, current, database

MAX_SELECTION = 5000


class LabelApproval(BaseModel):
    apply_labels: bool = Field(title="Подтверждаю указанное изменение меток")


def preview(client, acc, filters, add, remove, selected, *, single=False):
    change = mail.Changes(add_labels=add, remove_labels=remove)
    change.flags()
    items = folders.catalog(client, acc.email)
    folders.check_blocked_roots(items)
    if selected is None:
        selected = [i["folder"] for i in folders.active(items)]
    elif len(set(selected)) != len(selected) or not set(selected).issubset(
        {i["folder"] for i in items if i["selectable"] and i["mode"] != "blocked"}
    ):
        raise Problem("Выберите разные доступные папки.")
    total = 0
    groups = []
    summary = []
    samples = []
    for folder in selected:
        folders.allow(acc.email, folder, client)
        validity = client.select_folder(folder, readonly=True)[b"UIDVALIDITY"]
        matches = mail.matching_uids(client, acc, folder, validity, filters)
        ids = list(islice(matches, MAX_SELECTION - total + 1))
        if not ids and not single:
            continue
        total += len(ids)
        if total > MAX_SELECTION:
            raise Problem("В выборке больше 5000 писем. Уточните папки или период.")
        groups.append([folder, validity, ids])
        summary.append({"folder": folder, "count": len(ids)})
        if len(samples) < 5:
            examples = mail.summaries(
                client, acc, folder, validity, ids[: 5 - len(samples)]
            )
            samples.extend(
                {"ref": m["ref"], "subject": m["Subject"][:150]} for m in examples
            )
        folders.allow(acc.email, folder, client)
    key = secrets.token_hex(16) if total or single else None
    now = int(time.time())
    payload = {
        "single": single,
        "groups": groups,
        "connection": accounts.connection_id(acc),
        "add": add,
        "remove": remove,
        "filters": filters.model_dump(mode="json", exclude_none=True),
        "total": total,
    }
    with database() as db:
        db.execute("DELETE FROM label_plans WHERE expires<=?", (now,))
        if key:
            db.execute(
                "INSERT INTO label_plans(id,email,expires,payload) VALUES(?,?,?,?)",
                (key, acc.email, now + 86400, json.dumps(payload, ensure_ascii=False)),
            )
    if single:
        return {
            "job_id": str(UUID(key)),
            "account": acc.email,
            "folder": selected[0],
            "label": add[0],
            "total": total,
            "examples": samples,
        }
    return {
        "account": acc.email,
        "plan_id": key,
        "total": total,
        "folders": summary,
        "samples": samples,
        "add_labels": add,
        "remove_labels": remove,
        "expires_in_seconds": 86400,
    }


def _load(acc, key, single=False):
    with database() as db:
        row = db.execute(
            "SELECT * FROM label_plans WHERE id=? AND email=? AND expires>unixepoch()",
            (key, acc.email),
        ).fetchone()
    if not row:
        raise Problem("Выборка отсутствует или устарела. Создайте новый просмотр.")
    plan = json.loads(row["payload"])
    if plan.get("single", False) != single:
        raise Problem("Выберите идентификатор соответствующего типа разметки.")
    if plan.get("connection") != accounts.connection_id(acc):
        raise Problem("Подключение изменилось. Создайте новую выборку.")
    return row, plan


def lock():
    # Serialize manual edits and all bulk jobs, including undo of older plans.
    return FileLock(accounts.DATA / "label-jobs.lock", timeout=30)


def _scope(client, acc, plan):
    for folder, _, _ in plan["groups"]:
        folders.allow(acc.email, folder, client)


def status(acc, key, connect, after=0, *, single=False):
    if single and not 0 <= after <= 4294967295:
        raise Problem("Укажите корректный UID начала страницы.")
    _, plan = _load(acc, key, single)
    with connect(acc) as client:
        _scope(client, acc, plan)
    accounts.connection_id(acc)
    cursor = "uid" if single else "rowid"
    with database() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT * FROM label_plans WHERE id=? AND email=? AND expires>unixepoch()",
            (key, acc.email),
        ).fetchone()
        if not row:
            raise Problem("Выборка отсутствует или устарела. Создайте новый просмотр.")
        plan = json.loads(row["payload"])
        if single:
            # The journal can contain a partial page before its position is committed.
            states = dict(
                db.execute("SELECT uid,state FROM label_deltas WHERE plan=?", (key,))
            )
            counts = Counter(states.values())
        else:
            counts = dict(
                db.execute(
                    "SELECT state, COUNT(*) FROM label_deltas WHERE plan=? GROUP BY state",
                    (key,),
                )
            )
        problems = db.execute(
            f"""SELECT rowid,folder,validity,uid,flag,state FROM label_deltas WHERE plan=?
               AND {cursor}>? AND state IN ('changed','missing','uncertain') ORDER BY {cursor} LIMIT 101""",
            (key, after),
        ).fetchall()
    undo = plan.get("undo", False)
    remaining = counts.get("applied", 0) if undo else plan["total"] - row["position"]
    if single:
        folder, validity, uids = plan["groups"][0]
        if "applied" in counts:
            counts["added"] = counts.pop("applied")
        # Existing markers are deliberately absent from the undo journal.
        existing = sum(uid not in states for uid in uids[: row["position"]])
        if existing > 0:
            counts["existing"] = existing
        pending = sum(uid not in states for uid in uids[row["position"] :])
        if pending:
            counts["cancelled" if undo else "pending"] = pending
        return {
            "job_id": str(UUID(key)),
            "account": acc.email,
            "folder": folder,
            "validity": validity,
            "label": plan["add"][0],
            "undo": undo,
            "remaining": remaining,
            "counts": dict(counts),
            "exceptions": [
                {"uid": p["uid"], "state": p["state"]} for p in problems[:100]
            ],
            "next_after_uid": problems[99]["uid"] if len(problems) > 100 else None,
        }
    return {
        "plan_id": key,
        "total": plan["total"],
        "applied": row["position"],
        "undo": undo,
        "done": remaining == 0,
        "remaining": remaining,
        "counts": counts,
        "expires": row["expires"],
        "exceptions": [
            {
                "folder": f,
                "validity": v,
                "uid": uid,
                "label": mail.label_name(flag.encode()),
                "state": state,
            }
            for _, f, v, uid, flag, state in problems[:100]
        ],
        "next_after": problems[99][0] if len(problems) > 100 else None,
    }


async def apply(account, key, ctx, connect, *, undo=False, single=False):
    acc = current(account, "organize")
    row, plan = _load(acc, key, single)
    if not plan["total"]:
        return status(acc, key, connect, single=single)
    summary_position = row["position"]
    needs_approval = not plan.get("undo") and (undo or not row["confirmed"])
    if needs_approval:
        with connect(acc) as client:
            _scope(client, acc, plan)
        summary = {
            "ящик": acc.email,
            "добавить": plan["add"],
            "снять": plan["remove"],
            "фильтр": plan["filters"],
            "папки": [[f, len(ids)] for f, _, ids in plan["groups"]],
        }
        prompt = (
            f"Остановить разметку и отменить только подтверждённые изменения? Обработано {row['position']} из {plan['total']} писем."
            if undo
            else f"Изменить метки только у {plan['total']} выбранных писем?"
        )
        answer = await ctx.elicit(
            prompt + "\n" + json.dumps(summary, ensure_ascii=False), LabelApproval
        )
        if answer.action != "accept" or not answer.data or not answer.data.apply_labels:
            raise Problem("Изменение меток отменено.")
    try:
        with lock():
            acc = current(account, "organize")
            row, plan = _load(acc, key, single)
            if undo and not plan.get("undo"):
                if row["position"] != summary_position:
                    raise Problem(
                        "Позиция изменилась. Проверьте статус и повторите отмену."
                    )
                # Never allow further pages to start once cancellation is confirmed.
                plan["undo"] = True
                with database() as db:
                    db.execute(
                        "UPDATE label_plans SET payload=? WHERE id=?",
                        (json.dumps(plan), key),
                    )
            if plan.get("undo"):
                if undo:
                    _undo(acc, key, connect)
            elif row["position"] < plan["total"]:
                _process(acc, row, plan, connect)
            return status(acc, key, connect, single=single)
    except Timeout:
        raise Problem("Выборка уже обрабатывается. Повторите позже.") from None


def _supersede(db, first, uids, flags, key=None):
    if not flags:
        return
    slots = ",".join("?" for _ in uids)
    db.executemany(
        f"""UPDATE label_deltas SET state='changed'
           WHERE plan IN (SELECT id FROM label_plans WHERE email=? AND id IS NOT ?)
           AND state='applied' AND folder=? AND validity=? AND flag=? AND uid IN ({slots})""",
        [
            (first.account, key, first.folder, first.validity, flag, *uids)
            for flag in flags
        ],
    )


def modify(client, acc, refs, changes):
    result = mail.modify(client, acc, refs, changes)
    additions, removals = changes.flags()
    flags = [flag for flag in additions + removals if not flag.startswith("\\")]
    if flags:
        with database() as db:
            _supersede(db, refs[0], [r.uid for r in refs], flags)
    return result


def _snapshot(client, acc, refs):
    info = mail.checked_folder(client, refs[0], acc, write=True)
    allowed = {flag.decode().lower() for flag in info.get(b"PERMANENTFLAGS", ())}
    actual = client.get_flags([r.uid for r in refs])
    keys = {r.uid: mail.tag_identity(r.folder, r.validity, r.uid) for r in refs}
    labels = mail.local_labels(acc.email, keys.values())
    remote = {
        u: {flag.decode().lower() for flag in flags} for u, flags in actual.items()
    }
    local = {
        u: {mail.keyword(name).lower() for name in labels.get(k, [])}
        for u, k in keys.items()
    }
    return allowed, remote, local


def _process(acc, row, plan, connect):
    key, position = row["id"], row["position"]
    changes = mail.Changes(add_labels=plan["add"], remove_labels=plan["remove"])
    add, remove = changes.flags()
    offset = position
    for folder, validity, ids in plan["groups"]:
        if offset < len(ids):
            break
        offset -= len(ids)
    uids = ids[offset : offset + 100]
    refs = [
        mail.Ref(account=acc.email, folder=folder, validity=validity, uid=uid)
        for uid in uids
    ]
    with connect(acc) as client:
        allowed, remote, local = _snapshot(client, acc, refs)
        missing = set(uids) - remote.keys()
        if not plan.get("single") and set(remote) != set(uids):
            raise Problem("Часть писем уже перемещена. Обновите подборку.")
        if plan.get("single"):
            missing.update(uid for uid in uids if r"\deleted" in remote.get(uid, ()))
        deltas = []
        by_uid = {uid: [] for uid in uids}
        for flag in add + remove:
            token = flag.lower()
            on_disk = token not in allowed and r"\*" not in allowed
            for uid in uids:
                if uid in missing:
                    continue
                present = token in local[uid] or token in remote[uid]
                if present != (flag in add):
                    by_uid[uid].append(flag)
                    was_local = token in local[uid] if present else on_disk
                    deltas.append(
                        (key, folder, validity, uid, flag, flag in add, was_local)
                    )
        accounts.connection_id(acc)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if missing:
                db.executemany(
                    "INSERT OR IGNORE INTO label_deltas VALUES(?,?,?,?,?,1,0,'missing')",
                    [(key, folder, validity, uid, add[0]) for uid in missing],
                )
            # Only confirmed differences belong to the plan. A lost STORE response
            # followed by an already-set flag must not grant the right to erase it.
            db.executemany(
                "INSERT OR IGNORE INTO label_deltas VALUES(?,?,?,?,?,?,?,'uncertain')",
                deltas,
            )
        # Send only actual differences. An already-local keyword must not
        # appear on the server merely because its capabilities changed.
        batches = {}
        for ref in refs:
            if by_uid[ref.uid]:
                batches.setdefault(tuple(by_uid[ref.uid]), []).append(ref)
        for flags, batch in batches.items():
            delta = mail.Changes(
                add_labels=[
                    name for name in plan["add"] if mail.keyword(name) in flags
                ],
                remove_labels=[
                    name for name in plan["remove"] if mail.keyword(name) in flags
                ],
            )
            mail.modify(client, acc, batch, delta, expected_remote=remote)
            with database() as db:
                _supersede(db, batch[0], [ref.uid for ref in batch], flags, key)
        accounts.connection_id(acc)
    with database() as db:
        db.executemany(
            """UPDATE label_deltas SET state='applied'
               WHERE plan=? AND folder=? AND validity=? AND uid=? AND flag=? AND state='uncertain'""",
            [delta[:5] for delta in deltas],
        )
        db.executemany(
            "INSERT OR IGNORE INTO labels VALUES (?,?)",
            [(acc.email, name) for name in plan["add"]],
        )
        db.execute(
            "UPDATE label_plans SET position=?,confirmed=1 WHERE id=? AND email=?",
            (position + len(refs), key, acc.email),
        )


def _undo(acc, key, connect):
    with database() as db:
        rows = db.execute(
            """SELECT * FROM label_deltas WHERE plan=? AND state='applied'
               ORDER BY folder,flag,uid LIMIT 100""",
            (key,),
        ).fetchall()
    if not rows:
        return
    first = rows[0]
    folder, validity, flag = first["folder"], first["validity"], first["flag"]
    rows = [r for r in rows if r["folder"] == folder and r["flag"] == flag]
    refs = [
        mail.Ref(account=acc.email, folder=folder, validity=validity, uid=r["uid"])
        for r in rows
    ]
    safe = []
    states = {}
    with connect(acc) as client:
        allowed, remote, local = _snapshot(client, acc, refs)
        token = flag.lower()
        local_only = token not in allowed and r"\*" not in allowed
        for item, ref in zip(rows, refs):
            uid = ref.uid
            if uid not in remote:
                states[uid] = "missing"
                continue
            actual = (token in remote[uid], token in local[uid])
            expected = (not local_only, local_only) if item["added"] else (False, False)
            if actual != expected or local_only != item["local"]:
                states[uid] = "changed"
                continue
            safe.append(ref)
            states[uid] = "uncertain"
        accounts.connection_id(acc)
        sql = "UPDATE label_deltas SET state=? WHERE plan=? AND folder=? AND uid=? AND flag=?"
        with database() as db:
            db.executemany(sql, [(v, key, folder, u, flag) for u, v in states.items()])
        if safe:
            label = mail.label_name(flag.encode())
            changes = (
                mail.Changes(remove_labels=[label])
                if first["added"]
                else mail.Changes(add_labels=[label])
            )
            mail.modify(client, acc, safe, changes, expected_remote=remote)
            accounts.connection_id(acc)
            with database() as db:
                db.executemany(
                    sql, [("undone", key, folder, r.uid, flag) for r in safe]
                )
