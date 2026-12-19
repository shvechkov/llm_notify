"""Claude Code hook: `llm-notify hook` reads the event JSON on stdin and tells the broker
what this session is doing, so /sessions in Telegram can show it.

Rules: fast, silent, never fails the session. It prints to stdout only when /status was
requested for this session, and then only the fixed status prompt (as additionalContext).
Only coarse activity leaves the machine: tool name plus a short target (file name, the
command's description), never file contents, tool output or your prompts.
"""
import json
import os
import subprocess
import sys
from urllib.parse import urlparse

from . import client
from .redact import redact

EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Notification", "Stop"]


def _ancestors(limit=16):
    """Parent pid chain of this process (nearest first); the claude process is in it."""
    chain, pid = [], os.getppid()
    while pid > 1 and len(chain) < limit:
        chain.append(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except OSError:
            try:
                out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
                pid = int(out.stdout.strip() or 0)
            except Exception:
                break
    return chain


def describe_tool(name: str, inp: dict) -> str:
    name = name or "tool"
    if name == "Bash":
        desc = inp.get("description") or (str(inp.get("command", "")).split() or ["command"])[0]
        return f"Bash: {desc}"
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
    if name in ("Read", "Edit", "MultiEdit", "Write", "NotebookEdit") and path:
        return f"{name}: {os.path.basename(str(path))}"
    if name in ("Grep", "Glob"):
        return name
    if name == "WebFetch":
        return f"WebFetch: {urlparse(str(inp.get('url', ''))).hostname or ''}"
    if name in ("Task", "Agent"):
        return f"subagent: {inp.get('description', '')}"
    if name.startswith("mcp__"):
        parts = name.split("__")
        return f"{parts[1]}: {parts[-1]}" if len(parts) >= 3 else name
    return name


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    event = data.get("hook_event_name")
    if event not in EVENTS:
        return 0
    req = {"event": event, "chain": _ancestors()}
    if event == "PreToolUse":
        req["detail"] = redact(describe_tool(data.get("tool_name"), data.get("tool_input") or {}), max_len=80)
    elif event == "Notification":
        req["notification_type"] = data.get("notification_type")
    elif event == "Stop" and data.get("last_assistant_message"):
        req["last_reply"] = redact(" ".join(str(data["last_assistant_message"]).split()), max_len=300)
    resp = client.send_hook(req)
    if resp.get("inject") and event in ("PostToolUse", "UserPromptSubmit"):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": resp["inject"]}}))
    return 0
