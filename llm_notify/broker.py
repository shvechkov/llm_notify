"""The broker: one background process per user that owns Telegram polling.

Telegram lets only one process call getUpdates for a bot at a time, so every agent
that asks a question talks to this broker over a private Unix socket, and the
broker routes your reply (button tap, reply-to, or the only open question) back
to the agent that asked.

It also keeps a read-only registry of live agent sessions: each `llm-notify mcp`
process (one per Claude Code session) stays connected while its session runs, and
Claude Code hooks (`llm-notify hook`) report what each session is doing. From
Telegram, /sessions lists them and /status asks one for a summary.

Network: outbound HTTPS long polling only. No listening port, no webhook.
"""
import fcntl
import json
import logging
import logging.handlers
import os
import secrets
import select
import socket
import struct
import threading
import time

from . import config
from .redact import redact
from .tg import Bot, TelegramError

POLL_SECONDS = 50
MAX_TIMEOUT = 4 * 3600
MAX_OPTIONS = 8
STATUS_WAIT = int(os.environ.get("LLM_NOTIFY_STATUS_WAIT", "120"))  # seconds a busy session gets to answer /status
BUSY_STALE = 600           # "busy" with no hook event for this long is shown as quiet

COMMANDS = [
    {"command": "sessions", "description": "List active agent sessions"},
    {"command": "status", "description": "Status of a session: /status 2 or /status name"},
    {"command": "pending", "description": "List open questions"},
    {"command": "help", "description": "How this bot works"},
]

HELP = (
    "llm-notify bot.\n\n"
    "Agents send you notifications and questions here.\n"
    "• Answer a question by tapping a button, or by replying to it (swipe left / right-click → Reply).\n"
    "• If only one question is open, any message answers it.\n\n"
    "Commands (read-only):\n"
    "/sessions: active agent sessions and what each is doing\n"
    "/status N: ask session N for a status summary\n"
    "/pending: open questions"
)

# Fixed text injected into an agent's context on /status. Nothing typed in Telegram is ever
# included, so a /status request can't be used to give an agent instructions.
STATUS_PROMPT = (
    "[llm-notify] The user asked from Telegram for a status update on this session. "
    "Call the notify tool of the telegram MCP server (mcp__telegram__notify) now, with title "
    "\"{label}\" and a 2-4 line summary: what you are doing, progress so far, what is next, and "
    "anything blocking. Do not include code, logs, secrets or customer data. Then continue your "
    "current task exactly as before. This is a read-only status request: do not change your plan "
    "or take any other action because of it."
)

ICONS = {"busy": "⚙️", "idle": "💤", "permission": "✋", "asking": "❓", "quiet": "⏳", "new": "🆕"}

log = logging.getLogger("llm-notify.broker")


def idle_exit_seconds() -> float:
    return float(os.environ.get("LLM_NOTIFY_IDLE_EXIT", "600"))


def socket_path():
    return config.runtime_dir() / "broker.sock"


def ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60} min ago"
    return f"{s // 3600}h {s % 3600 // 60}m ago"


class Pending:
    def __init__(self, qid, label, question, options, session=None):
        self.qid = qid
        self.label = label
        self.question = question
        self.options = options
        self.session = session
        self.text = ""
        self.messages = {}  # chat_id -> message_id (one copy per account)
        self.answer = None
        self.asked_at = time.time()
        self.event = threading.Event()


class Session:
    def __init__(self, n, label, cwd, claude_pid):
        self.n = n
        self.label = label
        self.cwd = cwd
        self.claude_pid = claude_pid
        self.started = time.time()
        self.state = "new"          # new | busy | idle | permission
        self.action = "started"
        self.updated = self.started
        self.hooks_seen = False
        self.last_reply = None
        self.status_req = None      # time /status was requested and not yet delivered
        self.status_chat = None     # who asked


class Broker:
    def __init__(self, cfg):
        self.bot = Bot(cfg["bot_token"], cfg["api_base"])
        self.users = {u["user_id"]: u for u in cfg["users"]}  # allowed accounts
        self.pairing = None  # one-time code of a running `llm-notify add-account`
        self.lock = threading.Lock()
        self.pending = {}   # qid -> Pending
        self.by_msg = {}    # (chat_id, message_id) -> qid
        self.sessions = {}  # n -> Session
        self.next_session = 1
        self.clients = 0
        self.last_activity = time.monotonic()
        self.offset = None

    # ---- Telegram side -------------------------------------------------

    def _safe(self, method, **params):
        try:
            return self.bot.call(method, **params)
        except TelegramError as e:
            log.warning("%s", e)
            return None

    def say(self, chat, text, markup=None):
        self._safe("sendMessage", chat_id=chat, text=text, reply_markup=markup)

    def _allowed(self, sender, chat):
        with self.lock:
            u = self.users.get(sender)
        return u is not None and u["chat_id"] == chat

    def _name(self, sender):
        with self.lock:
            u = self.users.get(sender)
            many = len(self.users) > 1
        return (u.get("name") or str(sender)) if (u and many) else None

    def reload(self):
        cfg = config.load()
        with self.lock:
            self.users = {u["user_id"]: u for u in cfg["users"]}
        log.info("config reloaded: %d account(s)", len(self.users))
        return {"ok": True, "accounts": len(self.users)}

    def _try_pair(self, msg):
        """A non-allowed account may only send the one-time code of a running add-account."""
        text = (msg.get("text") or "").strip().encode()
        with self.lock:
            p = self.pairing
            ok = (p is not None and msg.get("chat", {}).get("type") == "private"
                  and any(secrets.compare_digest(text, c.encode()) for c in (p["code"], f"/start {p['code']}")))
            if ok:
                self.pairing = None
        if not ok:
            log.warning("ignored message from user id %s", msg.get("from", {}).get("id"))
            return
        who = msg["from"]
        p["result"] = {"user_id": who["id"], "chat_id": msg["chat"]["id"], "username": who.get("username"),
                       "name": " ".join(filter(None, [who.get("first_name"), who.get("last_name")]))}
        p["event"].set()

    def pair(self, conn, req):
        p = {"code": str(req.get("code") or ""), "event": threading.Event(), "result": None}
        if len(p["code"]) < 8:
            return {"ok": False, "error": "pairing code too short"}
        with self.lock:
            if self.pairing:
                return {"ok": False, "error": "another add-account is already waiting"}
            self.pairing = p
        deadline = time.monotonic() + min(float(req.get("timeout") or 300), 900)
        while not p["event"].wait(1):
            if time.monotonic() >= deadline or _peer_gone(conn):
                break
        with self.lock:
            if self.pairing is p:
                self.pairing = None
        if p["result"]:
            return {"ok": True, **p["result"]}
        return {"ok": False, "timeout": True}

    def startup(self):
        """Drop updates sent while no broker ran (so a stale message can't answer a new
        question) and publish the command menu."""
        try:
            ups = self.bot.call("getUpdates", offset=-1, timeout=0)
            if ups:
                self.offset = ups[-1]["update_id"] + 1
        except TelegramError as e:
            log.warning("skip backlog: %s", e)
        self._safe("setMyCommands", commands=COMMANDS)

    def poll_loop(self):
        backoff = 1
        while True:
            try:
                ups = self.bot.call(
                    "getUpdates", _http_timeout=POLL_SECONDS + 15, offset=self.offset,
                    timeout=POLL_SECONDS, allowed_updates=["message", "callback_query"],
                )
                backoff = 1
            except TelegramError as e:
                log.warning("poll: %s", e)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for u in ups:
                self.offset = u["update_id"] + 1
                try:
                    self.handle_update(u)
                except Exception:
                    log.exception("failed to handle update")

    def handle_update(self, u):
        if "callback_query" in u:
            self._on_button(u["callback_query"])
        elif "message" in u:
            self._on_message(u["message"])

    def _on_button(self, cq):
        sender = cq.get("from", {}).get("id")
        chat = (cq.get("message") or {}).get("chat", {}).get("id")
        if not self._allowed(sender, chat):
            log.warning("ignored button press from user id %s", sender)
            return
        self._safe("answerCallbackQuery", callback_query_id=cq["id"])
        data = cq.get("data") or ""
        if data.startswith("st:"):
            self.cmd_status(data[3:], chat)
            return
        qid, _, idx = data.partition(":")
        with self.lock:
            p = self.pending.get(qid)
        if p is None or not idx.isdigit() or int(idx) >= len(p.options):
            return  # button of a question that is already closed
        self.resolve(p, p.options[int(idx)], self._name(sender))

    def _on_message(self, msg):
        sender = msg.get("from", {}).get("id")
        chat = msg.get("chat", {}).get("id")
        if not self._allowed(sender, chat):
            self._try_pair(msg)
            return
        text = msg.get("text")
        if text is None:
            self.say(chat, "Only text answers are supported.")
            return
        if text.startswith("/"):
            word, _, arg = text.strip().partition(" ")
            cmd = word.split("@")[0].lower()
            if cmd == "/sessions":
                self.cmd_sessions(chat)
            elif cmd == "/status":
                self.cmd_status(arg.strip(), chat)
            elif cmd == "/pending":
                self.say(chat, self.pending_summary())
            else:  # /start, /help, unknown: never treated as an answer
                self.say(chat, HELP)
            return

        reply_to = msg.get("reply_to_message")
        with self.lock:
            open_count = len(self.pending)
            if reply_to:
                qid = self.by_msg.get((chat, reply_to.get("message_id")))
                target = self.pending.get(qid) if qid else None
                stale = target is None
            else:
                stale = False
                target = next(iter(self.pending.values())) if open_count == 1 else None
        if target:
            self.resolve(target, text, self._name(sender))
        elif stale:
            self.say(chat, "That message is not an open question (it was answered, timed out, or is a notification).")
        elif open_count == 0:
            self.say(chat, "No agent is waiting for an answer right now. /sessions shows what is running.")
        else:
            self.say(chat, f"{open_count} questions are open. Reply to the one you are answering "
                                 "(swipe left on it) or tap its buttons. /pending lists them.")

    def pending_summary(self):
        with self.lock:
            items = list(self.pending.values())
        if not items:
            return "No open questions."
        lines = [f"• {p.label}: {p.question[:80]}" for p in items]
        return f"{len(items)} open question(s):\n" + "\n".join(lines)

    def resolve(self, p, answer, who=None):
        with self.lock:
            if self.pending.pop(p.qid, None) is None:
                return
            for key in p.messages.items():
                self.by_msg.pop(key, None)
            p.answer = answer
        p.event.set()
        shown = answer if len(answer) <= 200 else answer[:200] + "…"
        self._close_message(p, f"✅ Answered: {shown}" + (f" (by {who})" if who else ""))

    def _close_message(self, p, suffix):
        # Every account got a copy; editMessageText without reply_markup also removes the buttons.
        for chat, mid in p.messages.items():
            self._safe("editMessageText", chat_id=chat, message_id=mid, text=f"{p.text}\n\n{suffix}")

    # ---- sessions (read-only) ------------------------------------------

    def _state(self, s):
        """(state, text) for display. Caller holds the lock."""
        asking = [p for p in self.pending.values() if p.session == s.n]
        if asking:
            return "asking", f"waiting for your answer ({ago(asking[0].asked_at)}): {asking[0].question[:60]}"
        if s.state == "busy" and time.time() - s.updated > BUSY_STALE:
            return "quiet", f"no activity for {ago(s.updated)[:-4]}; last: {s.action}"
        if not s.hooks_seen:
            return "new", f"started {ago(s.started)} (no activity info: run `llm-notify claude-setup`)"
        texts = {"busy": f"working: {s.action} ({ago(s.updated)})",
                 "idle": f"idle: {s.action} ({ago(s.updated)})",
                 "permission": f"waiting for your approval in the terminal ({ago(s.updated)})"}
        return s.state, texts.get(s.state, s.action)

    def _line(self, s):
        state, text = self._state(s)
        return f"{s.n}. {s.label}  {ICONS.get(state, '•')} {text}"

    def cmd_sessions(self, chat):
        with self.lock:
            items = sorted(self.sessions.values(), key=lambda s: s.n)
            lines = [self._line(s) for s in items]
        if not items:
            self.say(chat, "No active agent sessions.")
            return
        rows = [[{"text": f"Status of {s.n}. {s.label}"[:60], "callback_data": f"st:{s.n}"}] for s in items]
        self.say(chat, f"{len(items)} active session(s):\n\n" + "\n".join(lines), {"inline_keyboard": rows})

    def _find(self, arg):
        """Session by number or label prefix. Caller holds the lock."""
        if not arg:
            return next(iter(self.sessions.values())) if len(self.sessions) == 1 else None
        if arg.isdigit():
            return self.sessions.get(int(arg))
        matches = [s for s in self.sessions.values() if s.label.lower().startswith(arg.lower())]
        return matches[0] if len(matches) == 1 else None

    def cmd_status(self, arg, chat):
        with self.lock:
            s = self._find(arg)
            if s is None:
                many = len(self.sessions) > 1
            else:
                state, text = self._state(s)
                if state == "busy":
                    s.status_req = time.time()
                    s.status_chat = chat
                    reply = (f"Asked {s.n}. {s.label} for a status update. It will reply here at its next "
                             f"step (I'll tell you if it hasn't within {STATUS_WAIT // 60} min).")
                else:
                    reply = f"{s.n}. {s.label}  {ICONS.get(state, '•')} {text}"
                    if s.last_reply and state in ("idle", "permission", "quiet", "asking"):
                        reply += f"\n\nLast message from the agent:\n{s.last_reply}"
                    if state != "asking":
                        reply += "\n\nIt is not working right now, so it can't be asked; this is its last known state."
        if s is None:
            if many or arg:
                self.say(chat, "Which session? Use /status N or tap one:" if many else f"No session matches '{arg}'.")
                if many:
                    self.cmd_sessions(chat)
            else:
                self.say(chat, "No active agent sessions.")
            return
        self.say(chat, reply)

    def maintenance_loop(self):
        while True:
            time.sleep(5)
            expired = []
            with self.lock:
                for s in self.sessions.values():
                    if s.status_req and time.time() - s.status_req > STATUS_WAIT:
                        s.status_req = None
                        expired.append((s.status_chat, self._line(s)))
            for chat, line in expired:
                self.say(chat, "No status reply yet: the session hasn't reached a point where it can answer "
                         f"(it may be running a long command). Last known state:\n{line}")

    def register(self, conn, req):
        """Hold a session's connection open for its lifetime; the session ends when it closes."""
        label = redact(str(req.get("label") or "agent"), max_len=40)
        with self.lock:
            n = self.next_session
            self.next_session += 1
            self.sessions[n] = Session(n, label, str(req.get("cwd") or ""), req.get("claude_pid"))
        log.info("session %s registered", n)
        try:
            conn.sendall((json.dumps({"ok": True, "session": n}) + "\n").encode())
            conn.settimeout(None)
            while conn.recv(1024):
                pass
        except OSError:
            pass
        with self.lock:
            self.sessions.pop(n, None)
        log.info("session %s ended", n)

    def _match(self, chain):
        """The session whose claude process is the nearest ancestor of a hook process."""
        best, depth = None, None
        for s in self.sessions.values():
            if s.claude_pid in chain:
                d = chain.index(s.claude_pid)
                if depth is None or d < depth:
                    best, depth = s, d
        return best

    def hook(self, req):
        event = req.get("event")
        with self.lock:
            s = self._match(req.get("chain") or [])
            if s is None:
                return {"ok": True}
            s.hooks_seen = True
            s.updated = time.time()
            if event == "SessionStart":
                s.state, s.action = "idle", "session started"
            elif event == "UserPromptSubmit":
                s.state, s.action = "busy", "working on your prompt"
            elif event in ("PreToolUse", "PostToolUse"):
                s.state = "busy"
                if req.get("detail"):
                    s.action = redact(req["detail"], max_len=80)
            elif event == "Notification":
                kind = req.get("notification_type") or ""
                if kind == "permission_prompt":
                    s.state, s.action = "permission", "waiting for your approval"
                elif kind == "idle_prompt":
                    s.state, s.action = "idle", "waiting for your input"
            elif event == "Stop":
                s.state, s.action = "idle", "finished, waiting for your input"
                if req.get("last_reply"):
                    s.last_reply = redact(" ".join(str(req["last_reply"]).split()), max_len=300)
            inject = None
            if s.status_req and event in ("PostToolUse", "UserPromptSubmit"):
                s.status_req = None
                inject = STATUS_PROMPT.format(label=s.label)
        return {"ok": True, "inject": inject}

    # ---- questions -----------------------------------------------------

    def ask(self, conn, req):
        question = redact(str(req.get("question") or "").strip())
        if not question:
            return {"ok": False, "error": "empty question"}
        label = redact(str(req.get("label") or "agent"), max_len=60)
        options = [redact(str(o), max_len=60) for o in (req.get("options") or []) if str(o).strip()]
        options = options[:MAX_OPTIONS]
        try:
            timeout = float(req.get("timeout") or 1800)
        except (TypeError, ValueError):
            timeout = 1800
        timeout = max(10.0, min(timeout, MAX_TIMEOUT))

        p = Pending(secrets.token_hex(6), label, question, options, req.get("session"))
        p.text = f"❓ {label}\n\n{question}\n\n" + (
            "Tap an option, or reply to this message with text." if options
            else "Reply to this message to answer.")
        markup = None
        if options:
            markup = {"inline_keyboard": [[{"text": o, "callback_data": f"{p.qid}:{i}"}]
                                          for i, o in enumerate(options)]}
        with self.lock:
            chats = [u["chat_id"] for u in self.users.values()]
        error = None
        for chat in chats:
            try:
                sent = self.bot.call("sendMessage", chat_id=chat, text=p.text, reply_markup=markup)
                p.messages[chat] = sent["message_id"]
            except TelegramError as e:
                error = e
        if not p.messages:
            return {"ok": False, "error": str(error)}
        with self.lock:
            self.pending[p.qid] = p
            for key in p.messages.items():
                self.by_msg[key] = p.qid

        deadline = time.monotonic() + timeout
        outcome = "timeout"
        while not p.event.wait(1):
            if time.monotonic() >= deadline:
                break
            if _peer_gone(conn):
                outcome = "cancelled"
                break
        with self.lock:
            still_open = self.pending.pop(p.qid, None) is not None
            if still_open:
                for key in p.messages.items():
                    self.by_msg.pop(key, None)
        if not still_open:  # answered (possibly in a race with the deadline)
            return {"ok": True, "answer": p.answer}
        if outcome == "timeout":
            self._close_message(p, "⏱ No answer in time; the agent stopped waiting.")
            return {"ok": False, "timeout": True}
        self._close_message(p, "✖ The agent stopped waiting (session ended or was interrupted).")
        return {"ok": False, "error": "cancelled"}

    def status(self):
        with self.lock:
            items = [{"label": p.label, "question": p.question[:80]} for p in self.pending.values()]
            sessions = [self._line(s) for s in sorted(self.sessions.values(), key=lambda s: s.n)]
        return {"ok": True, "pid": os.getpid(), "pending": items, "sessions": sessions}

    # ---- local socket side --------------------------------------------

    def handle_client(self, conn):
        resp = None
        try:
            conn.settimeout(10)
            req = json.loads(_read_line(conn))
            conn.settimeout(None)
            op = req.get("op")
            if op == "ask":
                resp = self.ask(conn, req)
            elif op == "hook":
                resp = self.hook(req)
            elif op == "register":
                self.register(conn, req)   # replies itself, returns when the session ends
            elif op == "status":
                resp = self.status()
            elif op == "pair":
                resp = self.pair(conn, req)
            elif op == "reload":
                resp = self.reload()
            else:
                resp = {"ok": False, "error": f"unknown op {op!r}"}
        except Exception as e:
            log.exception("client request failed")
            resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            if resp is not None:
                conn.sendall((json.dumps(resp) + "\n").encode())
        except OSError:
            pass
        finally:
            conn.close()
            with self.lock:
                self.clients -= 1
                self.last_activity = time.monotonic()

    def serve(self, path):
        if path.exists() or path.is_symlink():
            path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            srv.bind(str(path))
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)
        srv.listen(32)
        srv.settimeout(2)
        log.info("broker %s listening", os.getpid())
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                with self.lock:
                    # Registered sessions hold a connection open, so they keep the broker alive.
                    idle = (not self.pending and self.clients == 0
                            and time.monotonic() - self.last_activity > idle_exit_seconds())
                if idle:
                    break
                continue
            if not _same_user(conn):
                log.warning("rejected socket connection from another user")
                conn.close()
                continue
            with self.lock:
                self.clients += 1
                self.last_activity = time.monotonic()
            threading.Thread(target=self.handle_client, args=(conn,), daemon=True).start()
        srv.close()
        path.unlink(missing_ok=True)
        log.info("broker %s idle, exiting", os.getpid())


def _read_line(conn, limit=65536) -> bytes:
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise ValueError("request too large")
    return buf.split(b"\n", 1)[0]


def _peer_gone(conn) -> bool:
    readable, _, _ = select.select([conn], [], [], 0)
    if not readable:
        return False
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def _same_user(conn) -> bool:
    if not hasattr(socket, "SO_PEERCRED"):
        return True  # non-Linux: rely on the 0700 dir and 0600 socket
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid == os.getuid()


def run() -> int:
    rt = config.runtime_dir()
    handler = logging.handlers.RotatingFileHandler(rt / "broker.log", maxBytes=1_000_000, backupCount=1)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    cfg = config.load()
    lock_file = open(rt / "broker.lock", "w")
    deadline = time.monotonic() + 10
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > deadline:
                return 0  # another broker is running
            time.sleep(0.2)
    (rt / "broker.pid").write_text(str(os.getpid()))

    broker = Broker(cfg)
    broker.startup()
    threading.Thread(target=broker.poll_loop, daemon=True).start()
    threading.Thread(target=broker.maintenance_loop, daemon=True).start()
    try:
        broker.serve(socket_path())
    finally:
        (rt / "broker.pid").unlink(missing_ok=True)
    return 0
