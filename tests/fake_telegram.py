"""In-process fake of the few Telegram Bot API methods llm-notify uses."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "111111:test-token-abcdefghijklmnopqrstuvwxyz"
ME = 42


class FakeTelegram:
    def __init__(self):
        self.cond = threading.Condition()
        self.updates = []
        self.next_update = 1
        self.next_mid = 100
        self.sent = []
        self.edits = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                m = re.fullmatch(r"/bot([^/]+)/(\w+)", self.path)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if not m or m.group(1) != TOKEN:
                    out, code = {"ok": False, "description": "Unauthorized"}, 401
                else:
                    out, code = {"ok": True, "result": fake.dispatch(m.group(2), body)}, 200
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def dispatch(self, method, p):
        with self.cond:
            if method == "getMe":
                return {"id": 1, "is_bot": True, "username": "test_bot"}
            if method == "getUpdates":
                offset = p.get("offset")
                if offset == -1:
                    return self.updates[-1:]
                if offset is not None:
                    self.updates = [u for u in self.updates if u["update_id"] >= offset]
                end = time.monotonic() + min(p.get("timeout", 0), 3)
                while not self.updates and time.monotonic() < end:
                    self.cond.wait(end - time.monotonic())
                return list(self.updates)
            if method == "sendMessage":
                msg = dict(p, message_id=self.next_mid)
                self.next_mid += 1
                self.sent.append(msg)
                self.cond.notify_all()
                return {"message_id": msg["message_id"], "chat": {"id": p["chat_id"]}, "text": p["text"]}
            if method == "editMessageText":
                self.edits.append(p)
                self.cond.notify_all()
                return True
            return True  # deleteWebhook, answerCallbackQuery

    # --- test helpers ---
    def push(self, update):
        with self.cond:
            update["update_id"] = self.next_update
            self.next_update += 1
            self.updates.append(update)
            self.cond.notify_all()

    def user_message(self, text, user_id=ME, chat_id=ME, reply_to=None):
        msg = {"message_id": 1, "from": {"id": user_id}, "chat": {"id": chat_id, "type": "private"}, "text": text}
        if reply_to is not None:
            msg["reply_to_message"] = {"message_id": reply_to}
        self.push({"message": msg})

    def press(self, data, user_id=ME, chat_id=None):
        self.push({"callback_query": {"id": "cb", "from": {"id": user_id}, "data": data,
                                      "message": {"chat": {"id": chat_id or user_id}}}})

    def wait_for(self, attr, pred, timeout=10, after=0):
        """Wait for a sent message / edit (index >= after) matching pred; return it."""
        end = time.monotonic() + timeout
        with self.cond:
            while True:
                for item in getattr(self, attr)[after:]:
                    if pred(item):
                        return item
                left = end - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"timed out waiting for {attr}: {getattr(self, attr)[after:]}")
                self.cond.wait(left)
