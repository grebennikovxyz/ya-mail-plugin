import argparse
import asyncio
import json
import sys
from uuid import UUID

from . import clients, lazy_cli, wizard
from .accounts import Problem, forget, profiles, retry_vault_cleanup


def start_background():
    from .delivery import recover
    from .updates import start

    retry_vault_cleanup()
    recover()
    start()
    lazy_cli.ensure_watch()


def main():
    cli = argparse.ArgumentParser(prog="ya-mail", description="Ya-Ma для Codex")
    actions = cli.add_subparsers(dest="action", required=True)
    lazy_cli.register(actions)
    monitor = actions.add_parser("watch", help="Почтовый дежурный")
    commands = monitor.add_subparsers(dest="watch_command", required=True)
    for command in (
        "run",
        "once",
        "status",
        "pause",
        "resume",
        "install",
        "uninstall",
        "service-status",
    ):
        commands.add_parser(command)
    for command in ("event", "retry", "dismiss"):
        commands.add_parser(command).add_argument("event_id")
    clients.register(actions)
    updates = actions.add_parser("updates", help="Проверка опубликованной версии Ya-Ma")
    setting = updates.add_mutually_exclusive_group()
    for flag in ("on", "off", "check"):
        setting.add_argument(
            "--" + flag, dest="update_mode", action="store_const", const=flag
        )
    setting.add_argument(
        "--no-author",
        dest="author",
        action="store_false",
        default=None,
        help="Отключить напоминание об авторе после обновлений",
    )
    setting.add_argument(
        "--author",
        dest="author",
        action="store_true",
        default=None,
        help="Включить напоминание об авторе после обновлений",
    )
    setup = actions.add_parser("connect", help="Мастер подключения")
    setup.add_argument(
        "--imap", action="store_true", help="Свой сервер IMAP и обычный пароль ящика"
    )
    interface = setup.add_mutually_exclusive_group()
    interface.add_argument(
        "--web",
        action="store_true",
        help="Мастер на plugins.grebennikov.xyz/ya-ma (по умолчанию)",
    )
    setup.add_argument(
        "--port", type=int, help="Явно запустить локальную форму на этом порту"
    )
    interface.add_argument("--terminal", action="store_true", help="Текстовый мастер")
    interface.add_argument(
        "--local", action="store_true", help="Локальный мастер без сайта"
    )
    config = actions.add_parser(
        "setup-origin", help="HTTPS-адрес формы подключения из чата"
    )
    config.add_argument("origin")
    actions.add_parser("status", help="Подключённые ящики и разрешения")
    phone = actions.add_parser(
        "approvals", help="Телефон владельца для подтверждения отправки"
    )
    phone.add_argument("operation", choices=("pair", "status", "revoke"))
    send = actions.add_parser(
        "send", help="Запросить отправку письма в формате JSON из stdin"
    )
    send.add_argument("account")
    send.add_argument(
        "--request-id",
        type=UUID,
        required=True,
        help="Один UUID на письмо, включая повторы",
    )
    status = actions.add_parser(
        "send-status", help="Проверить ранее запрошенную отправку"
    )
    status.add_argument("account")
    status.add_argument("request_id", type=UUID)
    status.add_argument("--wait-seconds", type=int, default=0)
    actions.add_parser(
        "cleanup-keys", help="Повторить удаление старых ключей после переподключения"
    )
    check = actions.add_parser(
        "check", help="Проверить список папок и поиск по INBOX без вывода писем"
    )
    check.add_argument("account")
    actions.add_parser("serve", help="MCP через stdio")
    actions.add_parser("serve-read", help="MCP только для чтения через stdio")
    http = actions.add_parser("serve-http", help="Личный MCP за HTTPS-прокси")
    http.add_argument("--public-origin", required=True)
    http.add_argument("--port", type=int, default=8775)
    http.add_argument("--rule-account", help="Ограничить шлюз одним ящиком и правилом")
    http.add_argument("--rule-id", help="Идентификатор правила для ограниченного шлюза")
    worker = actions.add_parser("deliver", help=argparse.SUPPRESS)
    worker.add_argument("job")
    read = actions.add_parser(
        "read", help="Экономичный разовый запуск Codex для чтения почты"
    )
    read.add_argument("--show-model", action="store_true")
    read.add_argument("prompt", nargs="?")
    actions.add_parser(
        "disconnect-360", help="Удалить ранее сохранённый токен версии 0.5.2"
    )
    logout = actions.add_parser(
        "disconnect", help="Удалить локальный доступ и позиции расписаний"
    )
    logout.add_argument("account")
    args = cli.parse_args()
    if args.action in ("approvals", "send", "send-status"):
        try:
            result = send_command(args)
        except Problem as exc:
            print(
                json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)
            )
            raise SystemExit(1) from None
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.action == "watch":
        from . import watch, watch_codex

        try:
            if args.watch_command == "event":
                watch_codex.serve(args.event_id)
                return
            if args.watch_command in ("run", "once"):
                result = watch.run(once=args.watch_command == "once")
            elif args.watch_command == "status":
                result = watch.status()
            else:
                action = (
                    "status"
                    if args.watch_command == "service-status"
                    else args.watch_command
                )
                result = watch.control(action, getattr(args, "event_id", None))
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except (Problem, ValueError) as exc:
            cli.exit(1, f"{exc}\n")
        return
    if args.action == "client-config":
        clients.dispatch(args)
        return
    if args.action == "serve-read":
        from .readonly import mcp

        mcp.run()
        return
    from . import updates as releases
    from .accounts import DATA
    from .plugin_catalog import catalog

    prior_state = (DATA / "mail.sqlite3").exists()
    releases.record_installation(prior_state)
    catalog.record_launch(prior_state)
    try:
        if args.action == "updates":
            value = releases.status(
                refresh=args.update_mode == "check",
                automatic={"on": True, "off": False}.get(args.update_mode),
                scheduled=args.update_mode is None and args.author is None,
            )
            if args.author is not None or (
                args.update_mode not in ("on", "off")
                and sys.stdin.isatty()
                and sys.stdout.isatty()
            ):
                value.update(releases.author_fields(enabled=args.author))
            print(json.dumps(value, ensure_ascii=False, indent=2))
        elif args.action == "cleanup-keys":
            print(json.dumps({"cleanup_pending": retry_vault_cleanup()}))
        elif args.action == "lazy":
            lazy_cli.dispatch(args)
        elif args.action in {"serve", "serve-http"}:
            if args.action == "serve-http":
                from .remote import serve

                if not 1 <= args.port <= 65535:
                    raise Problem("Укажите порт от 1 до 65535.")
                serve(
                    args.public_origin,
                    args.port,
                    rule_account=args.rule_account,
                    rule_id=args.rule_id,
                )
            else:
                from . import server

                start_background()
                server.interactive = True
                try:
                    server.register_local(server.mcp)
                    server.mcp.run()
                finally:
                    server.interactive = False
        elif args.action == "deliver":
            from .delivery import run

            run(args.job)
        elif args.action == "read":
            from .economy import launch

            raise SystemExit(launch(args.prompt, args.show_model))
        elif args.action == "disconnect-360":
            from .accounts import SERVICE, vault

            marker = DATA / "native-enabled"
            if marker.exists():
                backend = vault()
                if backend.get_password(SERVICE, "official-360"):
                    backend.delete_password(SERVICE, "official-360")
                marker.unlink(missing_ok=True)
        elif args.action == "setup-origin":
            from .chat_setup import configure

            configure(args.origin)
        elif args.action == "status":
            print(json.dumps(profiles(), ensure_ascii=False, indent=2))
        elif args.action == "check":
            from .accounts import current
            from .folders import allow
            from .transport import mailbox

            account = current(args.account)
            with mailbox(account) as client:
                allow(account.email, "INBOX", client)
                folders = client.list_folders()
                client.select_folder("INBOX", readonly=True)
                matches = client.search(["UNDELETED", "UNSEEN"])
                print(
                    json.dumps(
                        {
                            "imap": "OK",
                            "folder_count": len(folders),
                            "unread_count": len(matches),
                        }
                    )
                )
        elif args.action == "disconnect":
            custom = any(
                item["email"] == args.account.strip().lower()
                and item.get("provider") == "imap"
                for item in profiles()
            )
            forget(args.account)
            if custom:
                print(
                    "Локальный доступ отключён. Пароль на почтовом сервере не менялся."
                )
                return
            print(
                "Локальный доступ отключён. Для отзыва пароля удалите его на",
                wizard.PASSWORDS,
            )
        elif not args.terminal and (
            args.port is not None or (args.local and args.imap)
        ):
            from .web_wizard import serve

            port = args.port if args.port is not None else 8776
            if not 1 <= port <= 65535:
                raise Problem("Укажите порт от 1 до 65535.")
            serve(port, imap=args.imap)
        elif args.terminal and args.imap:
            wizard.terminal(imap=True)
        elif args.terminal:
            wizard.terminal()
        elif args.local:
            try:
                import tkinter
            except ImportError:
                wizard.terminal()
            else:
                try:
                    wizard.window()
                except tkinter.TclError:
                    wizard.terminal()
        else:
            import getpass
            import webbrowser

            from . import pairing

            email = "" if args.imap else input("Полный адрес ящика: ").strip()
            link = pairing.challenge(email, imap=args.imap)
            print("Персональная ссылка:", link["url"])
            print(
                "Если мастер не открылся, используйте резервную ссылку:",
                link["fallback_url"],
            )
            webbrowser.open(link["url"])
            prefix = "YM2" if args.imap else "YM1"
            result = pairing.finish(getpass.getpass(f"Код {prefix} из формы: ").strip())
            print(result["account"])
            if "warning" in result:
                print(result["warning"])
    except Problem as exc:
        cli.exit(1, f"{exc}\n")


def send_command(args):
    from . import approval_phone, outbox, server

    if args.action == "approvals":
        if args.operation == "pair":
            approval_phone.pair()
        elif args.operation == "revoke":
            approval_phone.revoke()
        return {"paired": bool(approval_phone.paired())}
    if args.action == "send-status":
        if not 0 <= args.wait_seconds <= 45:
            raise Problem("Укажите ожидание от 0 до 45 секунд.")
        rows = server.list_outbox(
            args.account, request_id=args.request_id, wait_seconds=args.wait_seconds
        )
        if len(rows) != 1:
            raise Problem(
                "Заявка в этом ящике не найдена. Не повторяйте отправку с новым UUID."
            )
        return rows[0]
    try:
        raw = (
            sys.stdin.buffer.read(40 * 1024 * 1024 + 1)
            if hasattr(sys.stdin, "buffer")
            else sys.stdin.read(40 * 1024 * 1024 + 1)
        )
        if len(raw) > 40 * 1024 * 1024:
            raise ValueError
        letter = outbox.Letter.model_validate_json(raw)
    except ValueError:
        raise Problem("Проверьте JSON письма, адресатов, текст и вложения.") from None
    server.interactive = True
    try:
        return asyncio.run(
            server.send_email(
                args.account, args.request_id, letter, None, confirmation="link"
            )
        )
    finally:
        server.interactive = False


if __name__ == "__main__":
    main()
