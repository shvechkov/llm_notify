"""Command line: llm-notify {setup,test,notify,ask,status,mcp,broker}."""
import argparse
import getpass
import sys
import time

from . import broker, client, config, mcp_server
from .tg import Bot, TelegramError


def cmd_setup(args) -> int:
    print("Step 1. In Telegram, open @BotFather, send /newbot, choose a name and a username,\n"
          "        and copy the token it gives you (looks like 123456789:AA...).\n"
          "        Recommended: in @BotFather also run /setjoingroups -> Disable.\n")
    token = getpass.getpass("Paste the bot token (input is hidden): ").strip()
    bot = Bot(token, args.api_base)
    try:
        me = bot.call("getMe")
        bot.call("deleteWebhook", drop_pending_updates=True)
    except TelegramError as e:
        print(f"Token rejected by Telegram: {e}")
        return 1
    print(f"\nStep 2. Bot found: @{me['username']}.\n"
          f"        Open https://t.me/{me['username']} on your phone, press Start (or send any message).\n"
          f"        Waiting up to 3 minutes...")
    offset = None
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            ups = bot.call("getUpdates", _http_timeout=40, offset=offset, timeout=25, allowed_updates=["message"])
        except TelegramError as e:
            print(f"  {e}; retrying")
            time.sleep(3)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            m = u.get("message")
            if not m:
                continue
            if m["chat"].get("type") != "private":
                print("  ignoring a message from a group; message the bot directly")
                continue
            who = m["from"]
            name = " ".join(filter(None, [who.get("first_name"), who.get("last_name")]))
            handle = f"@{who['username']}" if who.get("username") else "no username"
            answer = input(f"\n  Message from {name} ({handle}, user id {who['id']}). Is this you? [y/N] ")
            if answer.strip().lower() != "y":
                continue
            bot.call("getUpdates", offset=offset, timeout=0)  # confirm, so the broker won't see it
            path = config.save({"bot_token": token, "chat_id": m["chat"]["id"], "user_id": who["id"],
                                "api_base": args.api_base})
            bot.call("sendMessage", chat_id=m["chat"]["id"],
                     text="✅ llm-notify is set up. Agents will notify you and ask questions here.\n"
                          "Messages from anyone else are ignored.")
            print(f"\nDone. Config saved to {path} (mode 600).\n"
                  f"Only messages from user id {who['id']} will be accepted.")
            return 0
    print("Timed out waiting for your message. Run setup again.")
    return 1


def cmd_test(args) -> int:
    client.notify("Test notification from llm-notify ✅", "llm-notify")
    print("Sent. Check Telegram.")
    if args.ask:
        print("Now answer the test question in Telegram...")
        answer = client.ask("Test question: does answering from Telegram work?", ["Yes", "No"], 3, "llm-notify")
        print(f"Answer received: {answer}")
    return 0


def cmd_notify(args) -> int:
    client.notify(args.message, args.title)
    return 0


def cmd_ask(args) -> int:
    options = [o.strip() for o in args.options.split(",")] if args.options else None
    try:
        print(client.ask(args.question, options, args.timeout, args.title))
        return 0
    except client.Timeout as e:
        print(f"TIMEOUT: {e}", file=sys.stderr)
        return 2


def cmd_status(_args) -> int:
    try:
        cfg = config.load()
        print(f"config: {config.config_path()} (user id {cfg['user_id']})")
    except config.ConfigError as e:
        print(e)
    st = client.status()
    if st is None:
        print("broker: not running (it starts automatically on the first ask)")
        return 0
    print(f"broker: running, pid {st['pid']}, {len(st['pending'])} open question(s)")
    for p in st["pending"]:
        print(f"  - {p['label']}: {p['question']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="llm-notify", description="Telegram notifications and questions for LLM agents.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("setup", help="connect your Telegram bot (interactive)")
    p.add_argument("--api-base", default=config.DEFAULT_API_BASE, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("test", help="send a test notification")
    p.add_argument("--ask", action="store_true", help="also send a test question and wait for the answer")
    p.set_defaults(fn=cmd_test)

    p = sub.add_parser("notify", help="send a notification")
    p.add_argument("message")
    p.add_argument("--title")
    p.set_defaults(fn=cmd_notify)

    p = sub.add_parser("ask", help="ask a question, print the answer (exit 2 on timeout)")
    p.add_argument("question")
    p.add_argument("--options", help="comma-separated choices shown as buttons")
    p.add_argument("--timeout", type=float, default=30, help="minutes to wait (default 30)")
    p.add_argument("--title")
    p.set_defaults(fn=cmd_ask)

    sub.add_parser("status", help="show config and broker state").set_defaults(fn=cmd_status)
    sub.add_parser("mcp", help="run the MCP server on stdio").set_defaults(fn=lambda a: mcp_server.main())
    sub.add_parser("broker", help=argparse.SUPPRESS).set_defaults(fn=lambda a: broker.run())

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except config.ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    except (TelegramError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
