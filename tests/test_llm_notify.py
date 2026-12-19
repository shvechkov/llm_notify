"""End-to-end tests against a fake Telegram API. Run: python3 -m unittest discover -s tests -v"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTRY = ROOT / "llm-notify"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_telegram import ME, TOKEN, FakeTelegram  # noqa: E402

from llm_notify import client, config  # noqa: E402
from llm_notify.redact import redact  # noqa: E402

fake = None
tmp = None


def setUpModule():
    global fake, tmp
    tmp = tempfile.mkdtemp(prefix="llmn-")
    os.environ["LLM_NOTIFY_CONFIG"] = f"{tmp}/config.json"
    os.environ["XDG_RUNTIME_DIR"] = tmp
    os.environ["LLM_NOTIFY_IDLE_EXIT"] = "5"
    os.environ["LLM_NOTIFY_LABEL"] = "tests"
    os.environ["LLM_NOTIFY_STATUS_WAIT"] = "3"
    fake = FakeTelegram()
    config.save({"bot_token": TOKEN, "chat_id": ME, "user_id": ME, "api_base": fake.base})


def tearDownModule():
    pid_file = Path(tmp) / "llm-notify" / "broker.pid"
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass
    fake.server.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)


def ask_in_thread(*args, **kw):
    box = {}

    def run():
        try:
            box["answer"] = client.ask(*args, **kw)
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def is_question(text):
    return lambda m: m["text"].startswith("❓") and text in m["text"]


class RedactTest(unittest.TestCase):
    def test_secrets_removed(self):
        # Fake secrets, assembled at runtime so secret scanners (e.g. GitHub push
        # protection) don't flag this file. None of them are real credentials.
        pk = "PRIVATE " + "KEY-----"
        cases = [
            "password=hunter2", "api_key: 'abc def'", "AKIA" + "ABCDEFGHIJKLMNOP", "ghp_" + "a" * 36,
            "sk-" + "ant-api03-" + "abcdefghijklmnopqrstu", "Authorization: Bearer abc.def.ghijklmnop",
            "https://bob:s3cret@db.example.com/x", f"-----BEGIN RSA {pk}\nMIIE\n-----END RSA {pk}",
            ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0", "dozjgNryP4J3jVmNHl0w5N" + "_XgL0n3I9PlFUP0THsR8U"]),
            "key " + "Zx9KqLmN3pQr" + "StUvWxYz0123" + "456789AbCdEfGhIj",
        ]
        for c in cases:
            with self.subTest(c=c):
                out = redact(c)
                self.assertIn("[REDACTED", out)
        self.assertNotIn("hunter2", redact("password=hunter2"))
        self.assertNotIn("s3cret", redact("https://bob:s3cret@db.example.com/x"))

    def test_normal_text_kept(self):
        text = "Done: 3 tests fixed in commit 4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39, token rotation still TODO"
        self.assertEqual(redact(text), text)

    def test_truncated(self):
        self.assertLessEqual(len(redact("x " * 5000)), 1500)


class NotifyTest(unittest.TestCase):
    def test_notify_sends_redacted(self):
        n = len(fake.sent)
        client.notify("Build done. token=abc123", "proj")
        msg = fake.wait_for("sent", lambda m: "Build done" in m["text"], after=n)
        self.assertEqual(msg["chat_id"], ME)
        self.assertTrue(msg["text"].startswith("🔔 proj"))
        self.assertNotIn("abc123", msg["text"])


class AskTest(unittest.TestCase):
    def test_plain_message_answers_single_question(self):
        t, box = ask_in_thread("Deploy to staging?", None, 1)
        fake.wait_for("sent", is_question("Deploy to staging?"))
        fake.user_message("go ahead")
        t.join(10)
        self.assertEqual(box.get("answer"), "go ahead")
        fake.wait_for("edits", lambda e: "✅ Answered: go ahead" in e["text"])

    def test_button_answers(self):
        t, box = ask_in_thread("Pick one", ["Option A", "Option B"], 1)
        q = fake.wait_for("sent", is_question("Pick one"))
        data = q["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        fake.press(data)
        t.join(10)
        self.assertEqual(box.get("answer"), "Option B")

    def test_stranger_ignored(self):
        n = len(fake.sent)
        t, box = ask_in_thread("Stranger test?", None, 1)
        fake.wait_for("sent", is_question("Stranger test?"), after=n)
        fake.user_message("yes from attacker", user_id=999, chat_id=999)
        fake.press("whatever:0", user_id=999)
        time.sleep(2)
        self.assertTrue(t.is_alive(), "a stranger's message must not answer")
        self.assertFalse(any(m["chat_id"] == 999 for m in fake.sent), "never reply to strangers")
        fake.user_message("real answer")
        t.join(10)
        self.assertEqual(box.get("answer"), "real answer")

    def test_two_questions_need_reply_to(self):
        n = len(fake.sent)
        t1, b1 = ask_in_thread("First question", None, 1)
        t2, b2 = ask_in_thread("Second question", None, 1)
        fake.wait_for("sent", is_question("First question"), after=n)
        q2 = fake.wait_for("sent", is_question("Second question"), after=n)
        m = len(fake.sent)
        fake.user_message("ambiguous")
        fake.wait_for("sent", lambda s: "2 questions are open" in s["text"], after=m)
        fake.user_message("answer two", reply_to=q2["message_id"])
        t2.join(10)
        self.assertEqual(b2.get("answer"), "answer two")
        self.assertTrue(t1.is_alive())
        fake.user_message("answer one")  # only one open now
        t1.join(10)
        self.assertEqual(b1.get("answer"), "answer one")

    def test_reply_to_non_question_does_not_answer(self):
        client.notify("a notification")
        note = fake.wait_for("sent", lambda s: "a notification" in s["text"])
        n = len(fake.sent)
        t, box = ask_in_thread("Still open?", None, 1)
        fake.wait_for("sent", is_question("Still open?"), after=n)
        m = len(fake.sent)
        fake.user_message("oops", reply_to=note["message_id"])
        fake.wait_for("sent", lambda s: "not an open question" in s["text"], after=m)
        self.assertTrue(t.is_alive())
        fake.user_message("yes")
        t.join(10)
        self.assertEqual(box.get("answer"), "yes")

    def test_timeout(self):
        start = time.monotonic()
        with self.assertRaises(client.Timeout):
            client.ask("Nobody answers this", None, 0.2)  # 12 s
        self.assertGreater(time.monotonic() - start, 10)
        fake.wait_for("edits", lambda e: "Nobody answers this" in e["text"] and "No answer in time" in e["text"])

    def test_killed_agent_closes_question(self):
        n = len(fake.sent)
        proc = subprocess.Popen([sys.executable, str(ENTRY), "ask", "Killed agent question"])
        fake.wait_for("sent", is_question("Killed agent question"), after=n)
        proc.kill()
        proc.wait()
        fake.wait_for("edits", lambda e: "Killed agent question" in e["text"] and "stopped waiting" in e["text"])


class McpTest(unittest.TestCase):
    def test_protocol_and_tools(self):
        proc = subprocess.Popen([sys.executable, str(ENTRY), "mcp"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, bufsize=1)

        def rpc(obj):
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def read():
            return json.loads(proc.stdout.readline())

        try:
            rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}})
            self.assertEqual(read()["result"]["serverInfo"]["name"], "llm-notify")
            rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
            # the MCP server registers its session with the broker (in the background)
            end = time.monotonic() + 15
            while not any("tests" in line for line in (client.status() or {}).get("sessions", [])):
                self.assertLess(time.monotonic(), end, "MCP session never registered")
                time.sleep(0.2)
            m = len(fake.sent)
            fake.user_message("/sessions")
            fake.wait_for("sent", lambda s: "tests" in s["text"] and "active session" in s["text"], after=m)
            rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual({t["name"] for t in read()["result"]["tools"]}, {"notify", "ask"})

            rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "notify", "arguments": {"message": "via mcp"}}})
            r = read()
            self.assertEqual(r["id"], 3)
            self.assertFalse(r["result"]["isError"])

            n = len(fake.sent)
            rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                 "params": {"name": "ask", "arguments": {"question": "MCP question", "options": ["Yes", "No"]}}})
            fake.wait_for("sent", is_question("MCP question"), after=n)
            rpc({"jsonrpc": "2.0", "id": 5, "method": "ping"})  # must be answered while ask blocks
            self.assertEqual(read(), {"jsonrpc": "2.0", "id": 5, "result": {}})
            fake.user_message("Yes")
            r = read()
            self.assertEqual(r["id"], 4)
            self.assertEqual(r["result"]["content"][0]["text"], "The user answered: Yes")
        finally:
            proc.stdin.close()
            proc.wait(5)


def run_hook(payload):
    out = subprocess.run([sys.executable, str(ENTRY), "hook"], input=json.dumps(payload),
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    return out.stdout


class SessionsTest(unittest.TestCase):
    """Read-only session registry: /sessions, /status, hooks."""

    def setUp(self):
        # Pretend this test process is a `claude` process: hooks run as its children.
        self.conn = client._connect_or_start()
        self.conn.sendall((json.dumps({"op": "register", "label": "proj-a", "cwd": "/x/proj-a",
                                       "claude_pid": os.getpid()}) + "\n").encode())
        self.n = json.loads(client.broker._read_line(self.conn))["session"]

    def tearDown(self):
        self.conn.close()

    def command(self, text, pred):
        m = len(fake.sent)
        fake.user_message(text)
        return fake.wait_for("sent", pred, after=m)

    def test_sessions_and_status_flow(self):
        self.assertEqual(run_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                   "tool_input": {"command": "pytest -q", "description": "Run unit tests"}}), "")
        msg = self.command("/sessions", lambda s: "proj-a" in s["text"])
        self.assertIn("working: Bash: Run unit tests", msg["text"])
        self.assertIn(f"st:{self.n}", json.dumps(msg["reply_markup"]))

        # /status on a busy session: the fixed prompt is injected at its next tool call, once
        self.command(f"/status {self.n}", lambda s: "Asked" in s["text"] and "proj-a" in s["text"])
        out = json.loads(run_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash"}))
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "PostToolUse")
        self.assertIn("status update", ctx["additionalContext"])
        self.assertIn('"proj-a"', ctx["additionalContext"])
        self.assertEqual(run_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash"}), "")

        # idle: /status answers from the last known state, including the agent's last message
        run_hook({"hook_event_name": "Stop", "last_assistant_message": "All done, 3 files changed. password=hunter2"})
        msg = self.command("/status proj", lambda s: "proj-a" in s["text"])
        self.assertIn("idle", msg["text"])
        self.assertIn("All done, 3 files changed.", msg["text"])
        self.assertNotIn("hunter2", msg["text"])
        self.assertEqual(run_hook({"hook_event_name": "PostToolUse"}), "")  # nothing to inject

        run_hook({"hook_event_name": "Notification", "notification_type": "permission_prompt",
                  "message": "Claude needs your permission to use Bash"})
        msg = self.command("/sessions", lambda s: "proj-a" in s["text"])
        self.assertIn("waiting for your approval", msg["text"])

    def test_button_and_status_timeout(self):
        run_hook({"hook_event_name": "UserPromptSubmit", "prompt": "secret prompt text"})
        msg = self.command("/sessions", lambda s: "proj-a" in s["text"])
        self.assertNotIn("secret prompt text", msg["text"])  # prompts never leave the machine
        m = len(fake.sent)
        fake.press(f"st:{self.n}")
        fake.wait_for("sent", lambda s: "Asked" in s["text"], after=m)
        fake.wait_for("sent", lambda s: "No status reply yet" in s["text"], after=m, timeout=15)

    def test_session_shows_open_question_and_ends(self):
        t, box = ask_in_thread("Linked question?", None, 1, None, self.n)
        fake.wait_for("sent", is_question("Linked question?"))
        msg = self.command("/sessions", lambda s: "proj-a" in s["text"])
        self.assertIn("waiting for your answer", msg["text"])
        self.command("/unknown", lambda s: "Commands (read-only)" in s["text"])
        self.assertTrue(t.is_alive(), "an unknown /command must not answer a question")
        fake.user_message("ok")
        t.join(10)
        self.assertEqual(box.get("answer"), "ok")
        self.conn.close()
        time.sleep(0.5)
        self.command("/sessions", lambda s: "No active agent sessions" in s["text"])

    def test_unrelated_process_hook_is_ignored(self):
        self.conn.close()
        time.sleep(0.5)
        self.assertEqual(client.send_hook({"event": "PreToolUse", "chain": [1234567], "detail": "x"}),
                         {"ok": True})


class AccountsTest(unittest.TestCase):
    """Several Telegram accounts of the same person: pairing, broadcast, answer from any."""
    OTHER = 43

    def _set_accounts(self, extra):
        cfg = config.load()
        cfg["users"] = [u for u in cfg["users"] if u["user_id"] != self.OTHER] + extra
        config.save(cfg)
        client.reload_broker()

    def tearDown(self):
        self._set_accounts([])

    def test_pair_broadcast_answer_and_remove(self):
        start = len(fake.sent)
        box = {}
        t = threading.Thread(target=lambda: box.update(r=client.pair("abcdef1234", 20)), daemon=True)
        t.start()
        time.sleep(2)  # broker is now waiting for the code
        fake.user_message("/start wrongcode99", user_id=self.OTHER, chat_id=self.OTHER)
        fake.user_message("hello?", user_id=self.OTHER, chat_id=self.OTHER)
        time.sleep(1)
        self.assertTrue(t.is_alive(), "a wrong code must not pair")
        fake.user_message("/start abcdef1234", user_id=self.OTHER, chat_id=self.OTHER)
        t.join(10)
        self.assertEqual((box["r"]["user_id"], box["r"]["chat_id"]), (self.OTHER, self.OTHER))
        self.assertFalse(any(m["chat_id"] == self.OTHER for m in fake.sent[start:]),
                         "nothing is sent to an account before it is added")

        self._set_accounts([{"user_id": self.OTHER, "chat_id": self.OTHER, "name": "Phone 2"}])
        n = len(fake.sent)
        client.notify("hello both")
        fake.wait_for("sent", lambda m: m["chat_id"] == ME and "hello both" in m["text"], after=n)
        fake.wait_for("sent", lambda m: m["chat_id"] == self.OTHER and "hello both" in m["text"], after=n)

        n = len(fake.sent)
        ta, ans = ask_in_thread("Both accounts?", None, 1)
        fake.wait_for("sent", lambda m: m["chat_id"] == ME and "Both accounts?" in m["text"], after=n)
        copy = fake.wait_for("sent", lambda m: m["chat_id"] == self.OTHER and "Both accounts?" in m["text"], after=n)
        fake.user_message("from phone 2", user_id=self.OTHER, chat_id=self.OTHER, reply_to=copy["message_id"])
        ta.join(10)
        self.assertEqual(ans.get("answer"), "from phone 2")
        for chat in (ME, self.OTHER):
            fake.wait_for("edits", lambda e, c=chat: e["chat_id"] == c and "Both accounts?" in e["text"]
                          and "✅ Answered: from phone 2 (by Phone 2)" in e["text"])

        m = len(fake.sent)
        fake.user_message("/pending", user_id=self.OTHER, chat_id=self.OTHER)
        reply = fake.wait_for("sent", lambda s: "open question" in s["text"], after=m)
        self.assertEqual(reply["chat_id"], self.OTHER, "command replies go to the account that asked")

        self._set_accounts([])  # remove it again
        n = len(fake.sent)
        client.notify("only first")
        fake.wait_for("sent", lambda m: "only first" in m["text"], after=n)
        fake.user_message("/sessions", user_id=self.OTHER, chat_id=self.OTHER)
        time.sleep(1.5)
        self.assertFalse(any(m["chat_id"] == self.OTHER for m in fake.sent[n:]), "removed account is ignored")


if __name__ == "__main__":
    unittest.main()
