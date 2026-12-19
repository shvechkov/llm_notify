"""The broker: one background process per user that owns Telegram polling.

Telegram lets only one process call getUpdates for a bot at a time, so every agent
that asks a question talks to this broker over a private Unix socket, and the
broker routes your reply (button tap, reply-to, or the only open question) back
to the agent that asked. It starts on demand and exits after a quiet period.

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

HELP = (
    "llm-notify bot.\n\n"
    "Agents send you notifications and questions here.\n"
    "• Answer a question by tapping a button, or by replying to it (swipe left on the message).\n"
    "• If only one question is open, any message answers it.\n"
    "• /pending lists open questions."
)

log = logging.getLogger("llm-notify.broker")


def idle_exit_seconds() -> float:
    return float(os.environ.get("LLM_NOTIFY_IDLE_EXIT", "600"))


def socket_path():
    return config.runtime_dir() / "broker.sock"


class Pending:
    def __init__(self, qid, label, question, options):
        self.qid = qid
        self.label = label
        self.question = question
        self.options = options
        self.text = ""
        self.message_id = None
        self.answer = None
        self.event = threading.Event()


class Broker:
    def __init__(self, cfg):
        self.bot = Bot(cfg["bot_token"], cfg["api_base"])
        self.chat_id = cfg["chat_id"]
        self.user_id = cfg["user_id"]
        self.lock = threading.Lock()
        self.pending = {}   # qid -> Pending
        self.by_msg = {}    # telegram message_id -> qid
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

    def say(self, text):
        self._safe("sendMessage", chat_id=self.chat_id, text=text)

    def skip_backlog(self):
        """Drop updates sent while no broker ran, so a stale message can't answer a new question."""
        try:
            ups = self.bot.call("getUpdates", offset=-1, timeout=0)
            if ups:
                self.offset = ups[-1]["update_id"] + 1
        except TelegramError as e:
            log.warning("skip backlog: %s", e)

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
        if sender != self.user_id:
            log.warning("ignored button press from user id %s", sender)
            return
        self._safe("answerCallbackQuery", callback_query_id=cq["id"])
        qid, _, idx = (cq.get("data") or "").partition(":")
        with self.lock:
            p = self.pending.get(qid)
        if p is None or not idx.isdigit() or int(idx) >= len(p.options):
            return  # button of a question that is already closed
        self.resolve(p, p.options[int(idx)])

    def _on_message(self, msg):
        sender = msg.get("from", {}).get("id")
        chat = msg.get("chat", {}).get("id")
        if sender != self.user_id or chat != self.chat_id:
            log.warning("ignored message from user id %s in chat %s", sender, chat)
            return
        text = msg.get("text")
        if text is None:
            self.say("Only text answers are supported.")
            return
        cmd = text.strip().split("@")[0].lower()
        if cmd in ("/start", "/help"):
            self.say(HELP)
            return
        if cmd == "/pending":
            self.say(self.pending_summary())
            return

        reply_to = msg.get("reply_to_message")
        with self.lock:
            open_count = len(self.pending)
            if reply_to:
                qid = self.by_msg.get(reply_to.get("message_id"))
                target = self.pending.get(qid) if qid else None
                stale = target is None
            else:
                stale = False
                target = next(iter(self.pending.values())) if open_count == 1 else None
        if target:
            self.resolve(target, text)
        elif stale:
            self.say("That message is not an open question (it was answered, timed out, or is a notification).")
        elif open_count == 0:
            self.say("No agent is waiting for an answer right now.")
        else:
            self.say(f"{open_count} questions are open. Reply to the one you are answering "
                     "(swipe left on it) or tap its buttons. /pending lists them.")

    def pending_summary(self):
        with self.lock:
            items = list(self.pending.values())
        if not items:
            return "No open questions."
        lines = [f"• {p.label}: {p.question[:80]}" for p in items]
        return f"{len(items)} open question(s):\n" + "\n".join(lines)

    def resolve(self, p, answer):
        with self.lock:
            if self.pending.pop(p.qid, None) is None:
                return
            self.by_msg.pop(p.message_id, None)
            p.answer = answer
        p.event.set()
        shown = answer if len(answer) <= 200 else answer[:200] + "…"
        self._close_message(p, f"✅ Answered: {shown}")

    def _close_message(self, p, suffix):
        # editMessageText without reply_markup also removes the buttons.
        self._safe("editMessageText", chat_id=self.chat_id, message_id=p.message_id,
                   text=f"{p.text}\n\n{suffix}")

    # ---- local socket side --------------------------------------------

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

        p = Pending(secrets.token_hex(6), label, question, options)
        p.text = f"❓ {label}\n\n{question}\n\n" + (
            "Tap an option, or reply to this message with text." if options
            else "Reply to this message to answer.")
        markup = None
        if options:
            markup = {"inline_keyboard": [[{"text": o, "callback_data": f"{p.qid}:{i}"}]
                                          for i, o in enumerate(options)]}
        try:
            sent = self.bot.call("sendMessage", chat_id=self.chat_id, text=p.text, reply_markup=markup)
        except TelegramError as e:
            return {"ok": False, "error": str(e)}
        p.message_id = sent["message_id"]
        with self.lock:
            self.pending[p.qid] = p
            self.by_msg[p.message_id] = p.qid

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
                self.by_msg.pop(p.message_id, None)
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
        return {"ok": True, "pid": os.getpid(), "pending": items}

    def handle_client(self, conn):
        try:
            conn.settimeout(10)
            line = _read_line(conn)
            conn.settimeout(None)
            req = json.loads(line)
            op = req.get("op")
            if op == "ask":
                resp = self.ask(conn, req)
            elif op == "status":
                resp = self.status()
            else:
                resp = {"ok": False, "error": f"unknown op {op!r}"}
        except Exception as e:
            log.exception("client request failed")
            resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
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
        srv.listen(16)
        srv.settimeout(2)
        log.info("broker %s listening", os.getpid())
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                with self.lock:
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
    broker.skip_backlog()
    threading.Thread(target=broker.poll_loop, daemon=True).start()
    try:
        broker.serve(socket_path())
    finally:
        (rt / "broker.pid").unlink(missing_ok=True)
    return 0
