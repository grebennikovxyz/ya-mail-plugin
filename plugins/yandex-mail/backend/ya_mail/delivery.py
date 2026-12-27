"""Durable Ya-Ma undo window. Each pending message has one OS-locked local sender."""

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from . import accounts, approval, collector_replies, folders, knowledge, mail, outbox
from .accounts import Problem, current, database
from .transport import mailbox

WINDOW = 30


def preview(msg, sources=()):
    summary = {
        "from": str(msg["From"]),
        **{
            h.lower(): [a.addr_spec for v in msg.get_all(h, []) for a in v.addresses]
            for h in ("To", "Cc", "Bcc")
        },
        "subject": str(msg.get("Subject", "")),
        "attachments": [
            a.get_filename() or a.get_content_type() for a in msg.iter_attachments()
        ],
        "message_id": str(msg["Message-ID"]),
    }
    forwarded = []
    for part in msg.iter_attachments():
        if part.get_content_type() == "message/rfc822" and part.is_multipart():
            original = part.get_payload(0)
            forwarded.append(
                {
                    "filename": part.get_filename(),
                    "subject": str(original.get("Subject", ""))[:512],
                    "message_id": str(original.get("Message-ID", ""))[:512],
                }
            )
    if forwarded:
        if len(forwarded) == len(sources):
            for item, ref in zip(forwarded, sources):
                item["ref"] = ref.model_dump()
        summary["forwarded"] = forwarded
    return summary


def view(row):
    result = json.loads(row["result"]) if row["result"] else None
    if isinstance(result, dict):
        result.pop("edit_digest", None)
        if row["state"] == "saving_draft":
            result = {"check_drafts_for": result["check_drafts_for"]}
    state = outbox.delivery_state(row["state"], result)
    summary = json.loads(row["preview"])
    if state != "awaiting_confirmation":
        summary.pop("confirmation_url", None)
        summary.pop("expires_at", None)
    return {
        "job_id": row["id"],
        "request_id": row["request"]
        if not row["request"].startswith("draft:")
        else row["id"],
        "state": state,
        "status": {
            "awaiting_confirmation": "awaiting_confirmation",
            "queued": "queued",
            "dispatching": "queued",
            "finished": "sent",
        }.get(state, "error"),
        "sent_copy": (result or {}).get("sent_copy", "unchecked"),
        **summary,
        "due_at": datetime.fromtimestamp(row["due"], UTC).isoformat()
        if row["due"]
        else None,
        "result": result,
    }


def allowed(sources):
    for ref in sources:
        with database() as db:
            if not db.execute(
                "SELECT 1 FROM accounts WHERE email=?", (ref.account,)
            ).fetchone():
                raise Problem("Исходный ящик больше не подключён.")
        settings = folders.rules(ref.account)
        if any(mode == "blocked" for mode, _ in settings.values()):
            with mailbox(current(ref.account)) as client:
                folders.allow(ref.account, ref.folder, client)


def origins(ref):
    with database() as db:
        row = db.execute(
            "SELECT sources FROM draft_origins WHERE email=? AND ref=?",
            (ref.account, ref.model_dump_json()),
        ).fetchone()
    return collector_replies.load_sources(row[0]) if row else []


def spawn(job):
    kw = (
        {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        }
        if os.name == "nt"
        else {"start_new_session": True}
    )
    subprocess.Popen(
        [sys.executable, "-I", "-B", "-m", "ya_mail.cli", "deliver", job],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **kw,
    )


def recover():
    approval.expire()
    with database() as db:
        ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM delivery_jobs WHERE state IN ('awaiting_confirmation','queued','dispatching')"
            )
        ]
    for job in ids:
        spawn(job)


def previous(db, email, request, digest):
    row = db.execute(
        "SELECT id,request,state,due,digest,preview,result FROM delivery_jobs WHERE email=? AND request=?",
        (email, request),
    ).fetchone()
    if row:
        if row["digest"] != digest:
            raise Problem("Этот ключ отправки уже использован с другим содержимым.")
        return view(row)
    old = db.execute(
        "SELECT * FROM sends WHERE email=? AND request=?", (email, request)
    ).fetchone()
    if old:
        if old["digest"] != digest:
            raise Problem("Этот ключ отправки уже использован с другим содержимым.")
        result = json.loads(old["result"]) if old["result"] else None
        return {
            "state": outbox.delivery_state("finished", result)
            if result
            else "uncertain",
            "message_id": old["message_id"],
            "result": result,
        }


def direct_reply(msg, original, draft, reviewed_digest):
    """Match a local preview to our APPEND and the sole sender of the linked original."""
    if not reviewed_digest or not draft or "Cc" in msg or "Bcc" in msg:
        return None
    if (
        len(original.get_all("Message-ID", [])) != 1
        or msg.get_all("In-Reply-To") != [original["Message-ID"]]
        or len(original.get_all("From", [])) != 1
        or len(msg.get_all("To", [])) != 1
    ):
        return None
    sender = outbox.header_addresses(original, "From")
    if (
        len(sender) != 1
        or outbox.reply_addresses(original) != sender
        or outbox.header_addresses(msg, "To") != sender
    ):
        return None
    if outbox.matches_append(draft, msg, reviewed_digest):
        return sender[0].lower()
    return None


async def enqueue(acc, request, *args, **kwargs):
    # Serialize even the host prompt across concurrent clients and MCP processes.
    lock = str(uuid5(NAMESPACE_URL, acc.email + ":" + str(request)))
    with worker_lock(lock, prefix="request") as owner:
        if not owner:
            raise Problem("Запрос уже обрабатывается. Проверьте его через list_outbox.")
        return await _enqueue(acc, request, *args, **kwargs)


async def _enqueue(
    acc,
    request,
    fingerprint,
    msg,
    sources,
    draft,
    ctx,
    client,
    *,
    reviewed_digest=None,
    local=False,
    confirmation="auto",
):
    approval.expire()
    request = str(request)
    digest = hashlib.sha256(fingerprint).hexdigest()
    sources = list({s.model_dump_json(): s for s in sources}.values())
    allowed(sources)
    with database() as db:
        found = previous(db, acc.email, request, digest)
        if draft and not found:
            outbox.ensure_available(db, draft, msg.get("Message-ID"))
    if found:
        if found["state"] in ("queued", "awaiting_confirmation"):
            spawn(found["job_id"])
        return found
    if any(len(msg.get_all(field, [])) > 1 for field in ("Subject", "Message-ID")):
        raise Problem(
            "В черновике повторяется тема или Message-ID. Исправьте черновик."
        )
    if not msg.get("Message-ID"):
        msg["Message-ID"] = outbox.new_message_id(acc)
    with database() as db:
        bound = collector_replies.check(db, acc.email, msg, sources, draft)
    bound_original = None
    recipients = outbox.envelope(acc, msg)
    for h in ("To", "Cc", "Bcc"):
        if any(v.defects for v in msg.get_all(h, [])):
            raise Problem("Проверьте формат адресов в черновике.")
    summary = preview(msg, [s for s in sources if s != draft])
    risks = []
    reply_recipient = None
    # A reply addressed to a different person can be risky even when both are familiar.
    if msg.get("In-Reply-To"):
        for s in sources:
            if s == draft:
                continue
            with mailbox(current(s.account)) as origin:
                sender = mail.reply_source(origin, s, current(s.account))
            if s == bound:
                bound_original = sender
                collector_replies.prepare(s, acc.email, sender)
            if draft and len(sources) == 2:
                reply_recipient = direct_reply(msg, sender, draft, reviewed_digest)
            original = {a for a, _ in knowledge.addresses(sender, ("From",))}
            reply_to = [a for a, _ in knowledge.addresses(sender, ("Reply-To",))]
            summary.setdefault("reply_sources", []).append(
                {"From": sorted(original), "Reply-To": reply_to}
            )
            if {a.lower() for a in recipients} != original:
                risks.append("Получатель ответа отличается от From исходного письма.")
    risks.extend(knowledge.guard(client, acc, msg, reply_recipient=reply_recipient))
    if draft:
        with database() as db:
            earlier = db.execute(
                "SELECT protected FROM draft_origins WHERE ref=?",
                (draft.model_dump_json(),),
            ).fetchone()
        if earlier and earlier[0] == 2:
            risks.append("Проверьте адресатов исправленного черновика.")
    job = str(uuid4())
    payload = msg.as_bytes()
    review = approval.review(msg, summary, risks, job if draft else request, payload)
    revision = accounts.connection_id(acc)
    try:
        ticket = await approval.authorize(ctx, review, local, confirmation)
    except approval.Declined as exc:
        # Persist the decision without the message. A retry (even via link)
        # must return this same receipt instead of asking the owner again.
        with database() as db:
            db.execute(
                """INSERT INTO delivery_jobs(id,email,request,digest,state,preview,sources,draft_ref,result)
                   VALUES(?,?,?,?,'stopped',?,?,?,?)""",
                (
                    job,
                    acc.email,
                    request,
                    digest,
                    json.dumps(summary),
                    json.dumps([s.model_dump() for s in sources]),
                    draft.model_dump_json() if draft else None,
                    json.dumps({"error": str(exc)}),
                ),
            )
            return previous(db, acc.email, request, digest)
    if draft and mail.raw_message(client, draft, acc).as_bytes() != fingerprint:
        raise Problem("Черновик изменился. Откройте его снова и проверьте получателей.")
    allowed(sources)
    if ticket:
        summary.update(confirmation_url=ticket["url"], expires_at=review["expires"])
    summary["mime_sha256"] = review["digest"]
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        found = previous(db, acc.email, request, digest)
        if found:
            return found
        approval.check_connection(db, acc.email, revision)
        collector_replies.check(db, acc.email, msg, sources, draft, bound_original)
        if draft:
            outbox.ensure_available(db, draft, msg.get("Message-ID"))
            protection = db.execute(
                "SELECT protected FROM draft_origins WHERE ref=?",
                (draft.model_dump_json(),),
            ).fetchone()
            if protection and protection[0] < 0:
                raise Problem(
                    "Этот черновик заменён при правке. Выберите последнюю сохранённую версию."
                )
        if risks and not ticket:
            db.executemany(
                "DELETE FROM contact_choices WHERE email=? AND addr=?",
                [(acc.email, a.lower()) for a in recipients],
            )
        db.execute(
            "INSERT INTO delivery_jobs(id,email,request,digest,state,due,mime,preview,sources,draft_ref) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                job,
                acc.email,
                request,
                digest,
                "awaiting_confirmation" if ticket else "queued",
                None if ticket else time.time() + WINDOW,
                payload,
                json.dumps(summary),
                json.dumps([s.model_dump() for s in sources]),
                draft.model_dump_json() if draft else None,
            ),
        )
        db.execute(
            "INSERT INTO send_reviews VALUES(?,?,?,?,?)",
            (job, review["expires"], revision, review["digest"], json.dumps(ticket)),
        )
        result = view(
            db.execute("SELECT * FROM delivery_jobs WHERE id=?", (job,)).fetchone()
        )
    try:
        spawn(job)
    except OSError:
        stop(acc.email, job)
        raise Problem("Не удалось запустить отправитель. Письмо остановлено.") from None
    return result


def edit_digest(patch):
    return hashlib.sha256(json.dumps(patch, sort_keys=True).encode()).hexdigest()


def duplicate_edit(saved, patch):
    return not any(v is not None for v in patch.values()) or saved.get(
        "edit_digest"
    ) == edit_digest(patch)


def stop(email, job, *, edit_patch=None):
    requested = str(job)
    job = requested
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        seen = set()
        while True:
            if job in seen:
                raise Problem("Не удалось определить текущую версию отправки.")
            seen.add(job)
            row = db.execute(
                "SELECT state,result,draft_ref FROM delivery_jobs WHERE email=? AND id=?",
                (email, job),
            ).fetchone()
            if not row:
                raise Problem("Такой отправки нет в этом ящике.")
            result = json.loads(row["result"]) if row["result"] else None
            state = outbox.delivery_state(row["state"], result)
            if state == "edited":
                saved_ref = mail.Ref(**result["ref"])
            elif state in ("stopped", "failed") and row["draft_ref"]:
                saved_ref = mail.Ref.model_validate_json(row["draft_ref"])
            else:
                break
            current_ref = outbox.latest_revision(db, saved_ref)
            if state != "edited" and current_ref == saved_ref:
                break
            following = db.execute(
                "SELECT id,state FROM delivery_jobs WHERE email=? AND draft_ref=?",
                (email, current_ref.model_dump_json()),
            ).fetchone()
            if not following:
                break
            if (
                state == "edited"
                and edit_patch is not None
                and following["state"] in ("queued", "awaiting_confirmation")
                and duplicate_edit(result, edit_patch)
            ):
                # Retrying the completed edit must not cancel a later explicit send.
                break
            job = following[0]
        if state in ("awaiting_confirmation", "queued"):
            db.execute(
                """UPDATE delivery_jobs SET state='stopped',due=NULL,
                   mime=CASE WHEN state='awaiting_confirmation' AND ? THEN NULL ELSE mime END WHERE id=?""",
                (edit_patch is None, str(job)),
            )
            db.execute("DELETE FROM send_reviews WHERE job=?", (job,))
            state = "stopped"
        elif job == requested and state not in (
            "stopped",
            "edited",
            "saving_draft",
            "failed",
        ):
            raise Problem("Отменить уже нельзя. Проверьте статус отправки.")
    return {"job_id": job, "state": state}


def forget_stopped_copy(email, job):
    """Erase the local MIME payload while retaining its cancellation receipt."""
    with worker_lock(str(job), prefix="edit") as owner:
        if not owner:
            raise Problem("Сохранение правок ещё выполняется.")
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                """UPDATE delivery_jobs SET mime=NULL
                   WHERE email=? AND id=? AND state='stopped'""",
                (email, str(job)),
            ).rowcount:
                raise Problem(
                    "Можно удалить только копию остановленной отправки этого ящика."
                )
    return {"job_id": str(job), "state": "stopped", "copy_removed": True}


def sent_copy(email, message_id):
    # SMTP acceptance and the provider's IMAP archive are independent. Never APPEND or resend here.
    with mailbox(current(email)) as client:
        name = folders.verified_role(client, "sent")
        if not name:
            return "unavailable"
        folders.allow(email, name, client)
        info = client.select_folder(name, readonly=True)
        last = info[b"UIDNEXT"] - 1
        if last < 1:
            return "not_found"
        # Yandex does not consistently support SEARCH HEADER. Check the most recent
        # UID range with bounded PEEK, so a delayed copy can be rechecked later.
        lo = max(1, last - 99)
        rows = client.fetch(f"{lo}:{last}", [mail.HEADER_PEEK, "FLAGS"])
        for row in rows.values():
            if any(f.lower() == rb"\deleted" for f in row.get(b"FLAGS", ())):
                continue
            header = mail.fetched_headers(row)
            if list(map(str, header.get_all("Message-ID", []))) == [message_id] and [
                a.lower() for a in outbox.header_addresses(header, "From")
            ] == [email]:
                folders.allow(email, name, client)
                return "saved"
        return "not_found"


def verify_sent(email, receipt):
    if receipt["sent_copy"] == "saved":
        return
    try:
        status = sent_copy(email, receipt["message_id"])
    except Exception:  # noqa: BLE001 - An IMAP read cannot undo SMTP acceptance.
        status = "unavailable"
    receipt["sent_copy"] = status
    receipt["result"]["sent_copy"] = status
    with database() as db:
        db.execute(
            """UPDATE delivery_jobs SET result=json_set(result,'$.sent_copy',?)
                     WHERE email=? AND id=? AND state=? AND
                     json_extract(result,'$.sent_copy') IS NOT 'saved'""",
            (status, email, receipt["job_id"], receipt["state"]),
        )


def listing(email, job=None, draft_ref=None, request_id=None):
    approval.expire()
    draft = draft_ref.model_dump_json() if draft_ref else None
    with database() as db:
        rows = db.execute(
            """SELECT id,request,state,due,preview,result,sources FROM delivery_jobs
               WHERE email=? AND (? IS NULL OR id=?) AND (? IS NULL OR draft_ref=?)
               AND (? IS NULL OR request=? OR (request LIKE 'draft:%' AND id=?))
               ORDER BY rowid DESC LIMIT 100""",
            (email, job, job, draft, draft, request_id, request_id, request_id),
        ).fetchall()
    result = []
    for r in rows:
        try:
            allowed(collector_replies.load_sources(r["sources"]))
        except Problem:
            result.append({"job_id": r["id"], "state": r["state"], "restricted": True})
        else:
            receipt = view(r)
            if (job or request_id or draft) and receipt["state"] in (
                "finished",
                "partial",
                "uncertain",
            ):
                verify_sent(email, receipt)
            result.append(receipt)
    return result


def edit(account, job, patch):
    status = stop(current(account).email, job, edit_patch=patch)
    job = status["job_id"]
    if status["state"] not in ("stopped", "edited", "saving_draft", "failed"):
        raise Problem(
            f"Отменить уже нельзя. Проверьте отправку {job} ({status['state']})."
        )
    acc = current(account, "organize")
    with worker_lock(job, prefix="edit") as owner:
        if not owner:
            raise Problem("Отправка остановлена. Сохранение правок ещё выполняется.")
        return edit_locked(acc, job, patch)


def edit_locked(acc, job, patch):
    with database() as db:
        row = db.execute(
            "SELECT * FROM delivery_jobs WHERE email=? AND id=?", (acc.email, job)
        ).fetchone()
    sources = collector_replies.load_sources(row["sources"])
    allowed(sources)
    if row["draft_ref"]:
        previous_draft = mail.Ref.model_validate_json(row["draft_ref"])
        sources = [s for s in sources if s != previous_draft]
    if row["state"] == "saving_draft":
        marker = json.loads(row["result"])
        with mailbox(acc) as client:
            folder = mail.special(client, "drafts")
            recovered = outbox.find_saved_draft(
                client, acc, folder, marker["check_drafts_for"]
            )
        if recovered:
            ref, msg = recovered
            saved = outbox.registered_draft(acc, msg, sources, 2, folder, ref)
            saved["edit_digest"] = marker["edit_digest"]
        with database() as db:
            previous_ref = marker["previous_ref"]
            if previous_ref:
                db.execute(
                    "UPDATE draft_origins SET protected=? WHERE ref=?",
                    (-1 if recovered else 2, previous_ref),
                )
            if recovered:
                db.execute(
                    "UPDATE delivery_jobs SET state='edited',result=?,mime=NULL WHERE id=?",
                    (json.dumps(saved), job),
                )
            else:
                db.execute(
                    "UPDATE delivery_jobs SET state=?,result=? WHERE id=?",
                    (marker["previous_state"], marker["previous_result"], job),
                )
        return edit_locked(acc, job, patch)
    prior_ref = None
    patch_key = edit_digest(patch)
    if row["state"] == "edited":
        saved = json.loads(row["result"])
        prior_ref = mail.Ref(**saved["ref"])
        with database() as db:
            if outbox.latest_revision(db, prior_ref) != prior_ref:
                raise Problem("Этот черновик уже заменён. Откройте последнюю версию.")
        if duplicate_edit(saved, patch):
            return {k: v for k, v in saved.items() if k != "edit_digest"}
        with mailbox(acc) as client:
            msg = mail.raw_message(client, prior_ref, acc)
    else:
        if not row["mime"]:
            raise Problem(
                "Локальная копия недоступна. Откройте исходный черновик или создайте новое письмо."
            )
        if row["draft_ref"]:
            with database() as db:
                outbox.ensure_available(
                    db, mail.Ref.model_validate_json(row["draft_ref"])
                )
        msg = mail.PARSER.parsebytes(row["mime"])
    for key, val in patch.items():
        if val is None:
            continue
        if key == "text":
            part = msg.get_body(preferencelist=("plain",))
            if not part or (msg.get_body(preferencelist=("html",)) is not None):
                raise Problem(
                    "Отправка остановлена. Для этого HTML-письма сохраните черновик без замены текста и поправьте его в Почте."
                )
            part.set_content(val)
        else:
            del msg[key]
            if key == "subject":
                msg["Subject"] = val
            elif val:
                msg[key] = ", ".join(accounts.address(v) for v in val)
    del msg["Message-ID"]
    msg["Message-ID"] = outbox.new_message_id(acc)
    marker = json.dumps(
        {
            "check_drafts_for": str(msg["Message-ID"]),
            "previous_state": row["state"],
            "previous_result": row["result"],
            "previous_ref": prior_ref.model_dump_json() if prior_ref else None,
            "edit_digest": patch_key,
        }
    )
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        collector_replies.check(db, acc.email, msg, sources)
        if prior_ref:
            outbox.ensure_available(db, prior_ref)
        if not db.execute(
            "UPDATE delivery_jobs SET state='saving_draft',result=? WHERE id=? AND state=? AND result IS ?",
            (marker, job, row["state"], row["result"]),
        ).rowcount:
            raise Problem("Черновик уже сохраняется. Проверьте статус.")
        if prior_ref:
            key = prior_ref.model_dump_json()
            previous_job = db.execute(
                "SELECT state FROM delivery_jobs WHERE email=? AND draft_ref=?",
                (acc.email, key),
            ).fetchone()
            if previous_job and previous_job[0] not in ("queued", "stopped"):
                raise Problem(
                    "Черновик уже передан на отправку или изменён. Проверьте очередь."
                )
            db.execute(
                "UPDATE delivery_jobs SET state='stopped',due=NULL WHERE email=? AND draft_ref=? AND state='queued'",
                (acc.email, key),
            )
            db.execute("UPDATE draft_origins SET protected=2 WHERE ref=?", (key,))
    with mailbox(acc) as client:
        before = json.loads(row["preview"])
        after = preview(msg)
        changed = any(before[key] != after[key] for key in ("to", "cc", "bcc"))
        draft = outbox.save_draft(
            client, acc, msg, sources, protected=2 if changed else 1
        )
    with database() as db:
        if prior_ref:
            db.execute(
                "UPDATE draft_origins SET protected=-1 WHERE ref=?",
                (prior_ref.model_dump_json(),),
            )
        db.execute(
            "UPDATE delivery_jobs SET state='edited',mime=NULL,result=? WHERE id=?",
            (json.dumps(draft | {"edit_digest": patch_key}), job),
        )
    return draft


@contextmanager
def worker_lock(job, prefix="delivery"):
    path = accounts.DATA / (prefix + "-" + str(UUID(job)) + ".lock")
    with path.open("a+b") as f:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
        else:
            import fcntl

            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def finish(job, state, result):
    state = outbox.delivery_state(state, result)
    with database() as db:
        db.execute("DELETE FROM send_reviews WHERE job=?", (job,))
        db.execute(
            "UPDATE delivery_jobs SET state=?,result=?,due=NULL,mime=CASE WHEN ?='failed' THEN mime END WHERE id=?",
            (state, json.dumps(result), state, job),
        )
        if state == "finished" and result.get("accepted") and not result.get("refused"):
            db.execute(
                "UPDATE draft_origins SET protected=0 WHERE ref=(SELECT draft_ref FROM delivery_jobs WHERE id=?)",
                (job,),
            )


def reconcile(row):
    with database() as db:
        ledger = db.execute(
            "SELECT result FROM sends WHERE email=? AND request=?",
            (row["email"], row["request"]),
        ).fetchone()
    if ledger and ledger[0]:
        finish(row["id"], "finished", json.loads(ledger[0]))
    else:
        finish(
            row["id"],
            "uncertain",
            {"check_sent_for": json.loads(row["preview"])["message_id"]},
        )


def awake_time():
    # Linux/macOS monotonic uptime excludes suspend. On Windows QPC can include it.
    if sys.platform == "win32":
        import ctypes

        ticks = ctypes.c_uint64()
        if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(ticks)):
            return ticks.value / 10_000_000
    return time.monotonic()


def dispatch(row, last_tick, awake_tick=None):
    job = row["id"]
    sources = collector_replies.load_sources(row["sources"])

    def permissions(db):
        emails = sorted({row["email"], *(ref.account for ref in sources)})
        return [
            (
                list(
                    db.execute(
                        "SELECT mode,secret FROM accounts WHERE email=?", (email,)
                    )
                ),
                list(
                    db.execute(
                        "SELECT folder,delimiter,mode FROM folder_rules WHERE email=? ORDER BY folder",
                        (email,),
                    )
                ),
            )
            for email in emails
        ]

    try:
        msg = mail.PARSER.parsebytes(row["mime"])
        draft = (
            mail.Ref.model_validate_json(row["draft_ref"]) if row["draft_ref"] else None
        )
        original = None
        with database() as db:
            db.execute("BEGIN")
            approval.check_snapshot(db, row)
            snapshot = permissions(db)
            bound = collector_replies.check(db, row["email"], msg, sources, draft)
        acc = current(row["email"], "send")
        allowed(sources)
        if bound:
            hub = current(bound.account)
            with mailbox(hub) as client:
                original = mail.reply_source(client, bound, hub)
            with database() as db:
                collector_replies.check(db, acc.email, msg, sources, draft, original)
        if draft:
            with mailbox(acc) as client:
                live = mail.raw_message(client, draft, acc).as_bytes()
            if hashlib.sha256(live).hexdigest() != row["digest"]:
                raise Problem("Черновик изменился. Отправка остановлена.")
    except Exception as exc:  # noqa: BLE001 - Stop on every preflight failure.
        with database() as db:
            db.execute(
                "UPDATE delivery_jobs SET state='stopped', due=NULL,result=? WHERE id=? AND state='queued'",
                (
                    json.dumps(
                        {
                            "error": str(exc)
                            if isinstance(exc, Problem)
                            else "Не удалось проверить доступ."
                        }
                    ),
                    job,
                ),
            )
        return
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        if permissions(db) != snapshot:
            db.execute(
                "UPDATE delivery_jobs SET due=? WHERE id=? AND state='queued'",
                (now + WINDOW, job),
            )
            return
        if now < last_tick or (
            awake_tick is not None
            and abs(now - last_tick - (awake_time() - awake_tick)) > 0.5
        ):
            db.execute(
                "UPDATE delivery_jobs SET due=? WHERE id=? AND state='queued'",
                (now + WINDOW, job),
            )
            return
        if not db.execute(
            "UPDATE delivery_jobs SET state='dispatching',due=NULL WHERE id=? AND state='queued' AND due<=?",
            (job, now),
        ).rowcount:
            return

    def before_submit(db):
        # A permission or connection can change while SMTP authenticates.
        collector_replies.check(db, acc.email, msg, sources, draft, original)
        if (
            permissions(db) != snapshot
            or not db.execute(
                "SELECT 1 FROM delivery_jobs WHERE id=? AND state='dispatching'", (job,)
            ).fetchone()
        ):
            raise Problem("Права или подключение изменились. Отправка остановлена.")

    try:
        result = outbox.submit_digest(
            acc,
            row["request"],
            row["digest"],
            msg,
            before_submit=before_submit,
        )
    except Exception as exc:  # noqa: BLE001 - Reconcile even an unexpected SMTP failure.
        with database() as db:
            ledger = db.execute(
                "SELECT 1 FROM sends WHERE email=? AND request=?",
                (acc.email, row["request"]),
            ).fetchone()
        if ledger:
            reconcile(row)
        else:
            finish(
                job,
                "failed",
                {
                    "error": str(exc)
                    if isinstance(exc, Problem)
                    else "Ошибка отправителя."
                },
            )
    else:
        finish(job, "finished", result)


def run(job):
    with worker_lock(job) as owner:
        if not owner:
            return
        approval.wait(job)
        with database() as db:
            row = db.execute(
                "SELECT * FROM delivery_jobs WHERE id=?", (job,)
            ).fetchone()
            if not row:
                return
            if row["state"] == "queued":
                # A restarted sender never dispatches an overdue message immediately.
                now = time.time()
                due = (
                    now + WINDOW
                    if row["started"] or row["due"] < now + WINDOW - 3
                    else row["due"]
                )
                db.execute(
                    "UPDATE delivery_jobs SET started=1,due=? WHERE id=? AND state='queued'",
                    (due, job),
                )
        if row["state"] == "dispatching":
            reconcile(row)
            return
        last, last_awake = time.time(), awake_time()
        while True:
            now, awake = time.time(), awake_time()
            with database() as db:
                if (
                    now < last
                    or now - last > 3
                    or abs(now - last - (awake - last_awake)) > 0.5
                ):
                    db.execute(
                        "UPDATE delivery_jobs SET due=? WHERE id=? AND state='queued'",
                        (now + WINDOW, job),
                    )
                row = db.execute(
                    "SELECT state,due FROM delivery_jobs WHERE id=?", (job,)
                ).fetchone()
                if not row or row["state"] != "queued":
                    return
                if now >= row["due"]:
                    row = db.execute(
                        "SELECT * FROM delivery_jobs WHERE id=?", (job,)
                    ).fetchone()
            if now >= row["due"]:
                dispatch(row, now, awake)
            last, last_awake = now, awake
            time.sleep(0.35)
