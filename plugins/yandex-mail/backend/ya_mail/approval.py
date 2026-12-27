"""One immutable send request. A client argument or a link is never a decision."""

import asyncio
import hashlib
import json
import time
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, Field, ValidationError

from . import accounts, approval_phone, collector_replies, mail, outbox
from .accounts import Problem, database

TTL = 600


class Declined(Problem):
    """A final decision for this request, distinct from a transport failure."""


class ConfirmAddresses(BaseModel):
    owner_signature: str = Field(
        title="Подпись доверенного хоста Ya-Ma", pattern="^[0-9a-f]{128}$"
    )


def host_key():
    # Provisioned outside MCP. Never take the verification key from the caller.
    try:
        return (accounts.DATA / "approval" / "host.pub").read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise Problem("Проверьте доступ к открытому ключу хоста.") from None


def review_parts(msg):
    """Walk all alternatives, treating attached messages as opaque files."""
    if (
        msg.get_content_maintype() == "multipart"
        and msg.is_multipart()
        and not msg.is_attachment()
    ):
        for child in msg.iter_parts():
            yield from review_parts(child)
    else:
        yield msg


def review(msg, summary, warnings, request_id, payload):
    warnings = list(warnings)
    for original in summary.get("reply_sources", ()):
        sender = ", ".join(original["From"])
        reply = ", ".join(original["Reply-To"])
        if reply and reply != sender:
            warnings.append(
                f"Исходное письмо от {sender}. Адрес для ответа (Reply-To) {reply}."
            )
        elif original["From"] != summary["to"]:
            warnings.append(f"Исходное письмо от {sender}.")
    bodies = []
    details = []
    for item in review_parts(msg):
        if (
            item.get_content_maintype() == "text"
            and not item.is_attachment()
            and not item.get_filename()
        ):
            try:
                text = item.get_content(errors="strict")
            except (LookupError, UnicodeError, ValueError):
                raise Problem("Не удалось показать текст письма без потерь.") from None
            if bodies or item.get_content_type() != "text/plain":
                text = item.get_content_type() + "\n" + text
            bodies.append(text)
            continue
        data = item.as_bytes()
        name = item.get_filename() or item.get_content_type()
        details.append(
            f"{name} · MIME {len(data)} Б · SHA-256 {hashlib.sha256(data).hexdigest()}"
        )
    return {
        **{k: summary[k] for k in ("from", "to", "cc", "bcc", "subject", "message_id")},
        "kind": "review",
        "text": "\n\n".join(bodies),
        "warnings": warnings,
        "attachments": details,
        "request_id": str(request_id),
        "digest": hashlib.sha256(payload).hexdigest(),
        "expires": int(time.time()) + TTL,
    }


def can_elicit(ctx):
    if ctx is None:
        return False
    if not hasattr(ctx, "session"):
        return True  # in-process host adapter
    params = ctx.session.client_params
    capability = params and params.capabilities.elicitation
    return capability is not None and (
        capability.form is not None or capability.url is None
    )


async def authorize(ctx, details, local, confirmation):
    key = host_key() if confirmation == "auto" and can_elicit(ctx) else None
    if key is not None:
        prompt = "Ya-Ma/approve/v1\n" + json.dumps(
            {**details, "challenge": uuid4().hex}, ensure_ascii=False, sort_keys=True
        )
        try:
            async with asyncio.timeout(90):
                response = await ctx.elicit(prompt, ConfirmAddresses)
        except ValidationError:
            raise Problem(
                "Отправка не запланирована. Некорректный ответ хоста."
            ) from None
        except (McpError, TimeoutError) as exc:
            # Only a missing host capability permits falling back. A refusal is final.
            if isinstance(exc, McpError) and exc.error.code not in (-32601, -32602):
                raise Problem(
                    "Отправка не запланирована. Хост не подтвердил запрос."
                ) from None
        else:
            if response.action in ("decline", "cancel"):
                raise Declined("Отправка не запланирована. Владелец отклонил запрос.")
            if (
                response.action != "accept"
                or not response.data
                or host_key() != key
                or time.time() >= details["expires"]
            ):
                raise Problem("Отправка не запланирована.")
            try:
                signature = bytes.fromhex(response.data.owner_signature)
                Ed25519PublicKey.from_public_bytes(key).verify(
                    signature, prompt.encode("utf-8")
                )
            except (AttributeError, TypeError, ValueError, InvalidSignature):
                raise Problem(
                    "Отправка не запланирована. Подпись владельца не подтверждена."
                ) from None
            return None
    device = approval_phone.paired()
    if device:
        ticket = approval_phone.make_ticket(device, uuid4().hex, details)
        await asyncio.to_thread(approval_phone.publish, ticket)
        return ticket
    if local:
        from .approval_local import ticket

        return ticket(details)
    raise Problem(
        "Отправка не запланирована. Нет формы MCP. Для подтверждения с телефона "
        "владелец должен один раз запустить ya-mail approvals pair в личном терминале."
    )


def check_connection(db, email, revision):
    row = db.execute(
        "SELECT secret,mode FROM accounts WHERE email=?", (email,)
    ).fetchone()
    if (
        not row
        or row["mode"] != "send"
        or accounts.revision_of(row["secret"]) != revision
    ):
        raise Problem("Подключение отправителя изменилось. Отправка остановлена.")


def check_snapshot(db, row):
    record = db.execute(
        "SELECT * FROM send_reviews WHERE job=?", (row["id"],)
    ).fetchone()
    if not record:
        if "mime_sha256" in json.loads(row["preview"]):
            raise Problem("Подтверждение отправки недоступно.")
        return  # already queued by an earlier version
    check_connection(db, row["email"], record["revision"])
    if hashlib.sha256(row["mime"]).hexdigest() != record["digest"]:
        raise Problem("Письмо изменилось. Отправка остановлена.")
    return record


def abort(job, error):
    with database() as db:
        if db.execute(
            """UPDATE delivery_jobs SET state='stopped',mime=NULL,result=?
                       WHERE id=? AND state='awaiting_confirmation'""",
            (json.dumps({"error": error}), job),
        ).rowcount:
            db.execute("DELETE FROM send_reviews WHERE job=?", (job,))


def expire():
    with database() as db:
        jobs = db.execute(
            """SELECT job FROM send_reviews JOIN delivery_jobs ON job=id
                           WHERE state='awaiting_confirmation' AND expires<=?""",
            (time.time(),),
        ).fetchall()
    for (job,) in jobs:
        abort(job, "Срок подтверждения истёк. Письмо не отправлено.")


def pending(job):
    with database() as db:
        return (
            db.execute(
                """SELECT 1 FROM delivery_jobs WHERE id=? AND state='awaiting_confirmation'""",
                (job,),
            ).fetchone()
            is not None
        )


def decide(job, ticket):
    from . import approval_local

    if "device_id" not in ticket:
        return approval_local.wait(ticket, lambda: pending(job))
    while time.time() < ticket["expires"] and pending(job):
        try:
            decision = approval_phone.poll(ticket)
        except approval_phone.TemporaryError:
            decision = None
        if decision is not None:
            return decision
        time.sleep(2)
    return None


def wait(job):
    """Called under the delivery worker lock. Only a trusted UI may advance a job."""
    from . import delivery

    ticket = None
    try:
        with database() as db:
            row = db.execute(
                """SELECT * FROM delivery_jobs WHERE id=? AND state='awaiting_confirmation'""",
                (job,),
            ).fetchone()
            if not row:
                return
            review_row = check_snapshot(db, row)
            ticket = json.loads(review_row["ticket"])
        if review_row["expires"] <= time.time():
            raise Problem("Срок подтверждения истёк.")
        if ticket["digest"] != review_row["digest"]:
            raise Problem("Запрос подтверждения изменился.")
        sources = collector_replies.load_sources(row["sources"])
        delivery.allowed(sources)
        decision = decide(job, ticket)
        if decision != "send":
            raise Problem(
                "Отправка отменена владельцем."
                if decision == "cancel"
                else "Срок подтверждения истёк."
            )
        acc = delivery.current(row["email"], "send")
        delivery.allowed(sources)
        draft = (
            mail.Ref.model_validate_json(row["draft_ref"]) if row["draft_ref"] else None
        )
        msg = mail.PARSER.parsebytes(row["mime"])
        if draft:
            with delivery.mailbox(acc) as client:
                live = mail.raw_message(client, draft, acc).as_bytes()
            if hashlib.sha256(live).hexdigest() != row["digest"]:
                raise Problem("Черновик изменился. Отправка остановлена.")
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM delivery_jobs WHERE id=? AND state='awaiting_confirmation'",
                (job,),
            ).fetchone()
            if not current:
                return
            check = check_snapshot(db, current)
            if check["expires"] <= time.time() or check["digest"] != ticket["digest"]:
                raise Problem("Срок подтверждения истёк или письмо изменилось.")
            if "device_id" in ticket and approval_phone.paired() != ticket["device_id"]:
                raise Problem("Привязка телефона отозвана.")
            if draft:
                outbox.ensure_available(db, draft, msg.get("Message-ID"))
            collector_replies.check(db, acc.email, msg, sources, draft)
            db.executemany(
                "DELETE FROM contact_choices WHERE email=? AND addr=?",
                [(acc.email, a.lower()) for a in outbox.envelope(acc, msg)],
            )
            db.execute("UPDATE send_reviews SET ticket='null' WHERE job=?", (job,))
            db.execute(
                "UPDATE delivery_jobs SET state='queued',due=? WHERE id=?",
                (time.time() + delivery.WINDOW, job),
            )
    except Exception as exc:  # noqa: BLE001 - Stop on any worker or UI failure.
        abort(
            job,
            str(exc)
            if isinstance(exc, Problem)
            else "Не удалось проверить подтверждение.",
        )
    finally:
        if ticket and "device_id" in ticket:
            approval_phone.drop(ticket)
