"""Command line: llm-notify {setup,test,notify,ask,status,mcp,broker}."""
import argparse
import getpass
import json
import os
import secrets
import shlex
import shutil
import sys
import time
from pathlib import Path

from . import broker, client, config, hook, mcp_server
from .tg import Bot, TelegramError


def cmd_setup(args) -> int:
    print("Step 1. In Telegram, open @BotFather, send /newbot, choose a name and a username,\n"
          "        and copy the token it gives you (looks like 123456789:AA...).\n"
          "        Recommended: in @BotFather also run /setjoingroups -> Disable.\n")
    if config.config_path().exists():
        print(f"Note: this replaces {config.config_path()}. To add another Telegram account to the\n"
              f"existing bot instead, press Ctrl+C and run: llm-notify add-account\n")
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
            path = config.save({"bot_token": token, "api_base": args.api_base,
                                "users": [{"user_id": who["id"], "chat_id": m["chat"]["id"], "name": name}]})
            bot.call("sendMessage", chat_id=m["chat"]["id"],
                     text="✅ llm-notify is set up. Agents will notify you and ask questions here.\n"
                          "Messages from anyone else are ignored.")
            print(f"\nDone. Config saved to {path} (mode 600).\n"
                  f"Only messages from user id {who['id']} will be accepted.\n"
                  f"More Telegram accounts of yours: llm-notify add-account")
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
        ids = ", ".join(str(u["user_id"]) for u in cfg["users"])
        print(f"config: {config.config_path()} ({len(cfg['users'])} account(s): {ids})")
    except config.ConfigError as e:
        print(e)
    st = client.status()
    if st is None:
        print("broker: not running (it starts automatically on the first ask)")
        return 0
    print(f"broker: running, pid {st['pid']}, {len(st['pending'])} open question(s)")
    for p in st["pending"]:
        print(f"  - {p['label']}: {p['question']}")
    sessions = st.get("sessions") or []
    print(f"sessions: {len(sessions)}")
    for line in sessions:
        print(f"  {line}")
    return 0


def cmd_add_account(args) -> int:
    cfg = config.load()
    bot = Bot(cfg["bot_token"], cfg["api_base"])
    me = bot.call("getMe")
    code = secrets.token_hex(5)
    print(f"From the Telegram account you want to add, open this link and press Start:\n\n"
          f"  https://t.me/{me['username']}?start={code}\n\n"
          f"(or open @{me['username']} and send: {code})\n"
          f"The code works once, for {args.timeout:g} minutes. Waiting...")
    try:
        who = client.pair(code, args.timeout * 60)
    except client.Timeout as e:
        print(f"Timed out: {e}.")
        return 2
    handle = f"@{who['username']}" if who.get("username") else "no username"
    if any(u["user_id"] == who["user_id"] for u in cfg["users"]):
        print(f"{who['name']} ({handle}) is already connected.")
        return 0
    if input(f"\nCode received from {who['name']} ({handle}, user id {who['user_id']}). "
             f"Add this account? [y/N] ").strip().lower() != "y":
        print("Not added.")
        return 1
    cfg["users"].append({"user_id": who["user_id"], "chat_id": who["chat_id"], "name": who["name"]})
    config.save(cfg)
    client.reload_broker()
    bot.call("sendMessage", chat_id=who["chat_id"],
             text="✅ This account is now connected to llm-notify. You get every notification and question;\n"
                  "any connected account can answer. /help for commands.")
    print(f"Added. {len(cfg['users'])} accounts connected.")
    return 0


def cmd_accounts(_args) -> int:
    cfg = config.load()
    for u in cfg["users"]:
        print(f"{u['user_id']}  {u.get('name') or ''}")
    return 0


def cmd_remove_account(args) -> int:
    cfg = config.load()
    keep = [u for u in cfg["users"] if u["user_id"] != args.user_id]
    if len(keep) == len(cfg["users"]):
        print(f"No connected account with user id {args.user_id}. See: llm-notify accounts")
        return 1
    if not keep:
        print("That is the last account; use llm-notify setup to start over instead.")
        return 1
    cfg["users"] = keep
    config.save(cfg)
    client.reload_broker()
    print(f"Removed. {len(keep)} account(s) connected.")
    return 0


def claude_settings_snippet() -> dict:
    command = f"{shlex.quote(str(client.ENTRY))} hook"
    hooks = {}
    for event in hook.EVENTS:
        group = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        if event in ("PreToolUse", "PostToolUse", "Notification", "SessionStart"):
            group = {"matcher": "*", **group}
        hooks[event] = [group]
    return {"permissions": {"allow": ["mcp__telegram__notify", "mcp__telegram__ask"]}, "hooks": hooks}


def cmd_claude_setup(args) -> int:
    snippet = claude_settings_snippet()
    if args.print:
        print(json.dumps(snippet, indent=2))
        return 0
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    path = Path(args.settings) if args.settings else base / "settings.json"
    settings = json.loads(path.read_text()) if path.exists() else {}
    if path.exists():
        backup = path.with_name(path.name + ".bak-llm-notify")
        shutil.copy2(path, backup)
        print(f"backup: {backup}")
    allow = settings.setdefault("permissions", {}).setdefault("allow", [])
    added = [r for r in snippet["permissions"]["allow"] if r not in allow]
    allow.extend(added)
    command = f"{shlex.quote(str(client.ENTRY))} hook"
    hooks = settings.setdefault("hooks", {})
    new_events = []
    for event, groups in snippet["hooks"].items():
        existing = hooks.setdefault(event, [])
        if any(h.get("command", "").endswith("llm-notify hook") for g in existing for h in g.get("hooks", [])):
            continue
        existing.extend(groups)
        new_events.append(event)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    print(f"updated {path}")
    print(f"  allowed tools: {', '.join(added) or 'already there'}")
    print(f"  hooks ({command}): {', '.join(new_events) or 'already there'}")
    print("Start a new Claude Code session (or /resume) for it to take effect.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="llm-notify", description="Telegram notifications and questions for LLM agents.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("setup", help="connect your Telegram bot (interactive)")
    p.add_argument("--api-base", default=config.DEFAULT_API_BASE, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("add-account", help="connect another Telegram account of yours (one-time code)")
    p.add_argument("--timeout", type=float, default=5, help="minutes the code is valid (default 5)")
    p.set_defaults(fn=cmd_add_account)

    sub.add_parser("accounts", help="list connected Telegram accounts").set_defaults(fn=cmd_accounts)

    p = sub.add_parser("remove-account", help="disconnect a Telegram account")
    p.add_argument("user_id", type=int)
    p.set_defaults(fn=cmd_remove_account)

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
    p = sub.add_parser("claude-setup", help="add llm-notify hooks + tool permissions to Claude Code settings")
    p.add_argument("--print", action="store_true", help="only print the settings snippet")
    p.add_argument("--settings", help="settings.json path (default: ~/.claude/settings.json)")
    p.set_defaults(fn=cmd_claude_setup)

    sub.add_parser("hook", help=argparse.SUPPRESS).set_defaults(fn=lambda a: hook.main())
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
