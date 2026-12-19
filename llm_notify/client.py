"""Used by the MCP server and the CLI: send a notification, or ask through the broker."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import broker, config
from .redact import redact
from .tg import Bot, TelegramError

ENTRY = Path(__file__).resolve().parent.parent / "llm-notify"


class Timeout(Exception):
    pass


def default_label() -> str:
    project = os.environ.get("CLAUDE_PROJECT_DIR")  # set by Claude Code for MCP servers and hooks
    return (os.environ.get("LLM_NOTIFY_LABEL") or (Path(project).name if project else "")
            or Path.cwd().name or "agent")


def notify(message: str, title: str | None = None) -> None:
    cfg = config.load()
    label = redact(title or default_label(), max_len=60)
    text = f"🔔 {label}\n\n{redact(message)}"
    bot = Bot(cfg["bot_token"], cfg["api_base"])
    errors = []
    for u in cfg["users"]:  # every connected account gets it
        try:
            bot.call("sendMessage", chat_id=u["chat_id"], text=text)
        except TelegramError as e:
            errors.append(e)
    if len(errors) == len(cfg["users"]):
        raise errors[0]


def ask(question: str, options=None, timeout_minutes: float = 30, title: str | None = None,
        session: int | None = None) -> str:
    """Block until the user answers on Telegram. Raises Timeout if nobody answers in time."""
    timeout = max(10.0, float(timeout_minutes) * 60)
    resp = _request({
        "op": "ask", "question": question, "options": list(options or []),
        "timeout": timeout, "label": title or default_label(), "session": session,
    }, wait=timeout + 120)
    if resp.get("ok"):
        return resp["answer"]
    if resp.get("timeout"):
        raise Timeout(f"no answer within {timeout_minutes:g} minutes")
    raise RuntimeError(resp.get("error", "unknown broker error"))


def status():
    """Broker status, or None if no broker is running (does not start one)."""
    try:
        s = _connect()
    except OSError:
        return None
    with s:
        s.settimeout(10)
        s.sendall(b'{"op": "status"}\n')
        line = broker._read_line(s)
    return json.loads(line) if line else None


def _connect():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(broker.socket_path()))
    except OSError:
        s.close()
        raise
    return s


def _spawn_broker():
    log = open(config.runtime_dir() / "broker.out", "ab")
    # Own session and no inherited stdio: the MCP server's stdout must stay clean JSON-RPC.
    subprocess.Popen([sys.executable, str(ENTRY), "broker"], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=log, start_new_session=True, close_fds=True, cwd="/")
    log.close()


def _connect_or_start(wait=15):
    try:
        return _connect()
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    _spawn_broker()
    deadline = time.monotonic() + wait
    while True:
        try:
            return _connect()
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"llm-notify broker did not start; see {config.runtime_dir() / 'broker.log'}") from None
            time.sleep(0.2)


def _request(req: dict, wait: float) -> dict:
    config.load()  # fail early with a clear message if not set up
    for _attempt in range(3):
        s = _connect_or_start()
        try:
            s.settimeout(wait)
            s.sendall((json.dumps(req) + "\n").encode())
            line = broker._read_line(s)
            if line:
                return json.loads(line)
        except (ConnectionResetError, BrokenPipeError):
            pass  # broker was shutting down as we connected; start a new one
        finally:
            s.close()
        time.sleep(0.5)
    raise RuntimeError(f"could not reach the llm-notify broker; see {config.runtime_dir() / 'broker.log'}")


def keep_session_registered(on_change, stop=None):
    """Register this agent session with the broker and hold the connection for the session's
    lifetime (the broker shows it in /sessions). Reconnects if the broker restarts.
    Runs forever; call it in a daemon thread. on_change(session_number_or_None)."""
    backoff = 1
    while not (stop and stop.is_set()):
        try:
            config.load()
        except config.ConfigError:
            return  # not set up: nothing to register with
        s = None
        try:
            s = _connect_or_start()
            s.settimeout(10)
            s.sendall((json.dumps({"op": "register", "label": default_label(), "cwd": os.getcwd(),
                                   "claude_pid": os.getppid()}) + "\n").encode())
            resp = json.loads(broker._read_line(s) or b"{}")
            on_change(resp.get("session"))
            backoff = 1
            s.settimeout(None)
            while s.recv(1024):
                pass
        except Exception:
            pass
        finally:
            if s:
                s.close()
            on_change(None)
        time.sleep(backoff)
        backoff = min(backoff * 2, 30)


def send_hook(req: dict, timeout: float = 2) -> dict:
    """Report a hook event to a running broker. Never starts one, never raises."""
    try:
        s = _connect()
    except OSError:
        return {}
    try:
        s.settimeout(timeout)
        s.sendall((json.dumps(dict(req, op="hook")) + "\n").encode())
        return json.loads(broker._read_line(s) or b"{}")
    except (OSError, ValueError):
        return {}
    finally:
        s.close()


def pair(code: str, timeout: float = 300) -> dict:
    """Wait (through the broker, which owns polling) for a new account to send the one-time code."""
    resp = _request({"op": "pair", "code": code, "timeout": timeout}, wait=timeout + 60)
    if resp.get("ok"):
        return resp
    if resp.get("timeout"):
        raise Timeout(f"no code received within {timeout / 60:g} minutes")
    raise RuntimeError(resp.get("error", "unknown broker error"))


def reload_broker() -> None:
    """Tell a running broker to re-read the config (accounts). No-op if none is running."""
    try:
        s = _connect()
    except OSError:
        return
    with s:
        s.settimeout(10)
        s.sendall(b'{"op": "reload"}\n')
        broker._read_line(s)
