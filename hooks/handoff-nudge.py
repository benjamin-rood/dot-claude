#!/usr/bin/env python3
"""Ask a session to write its handoff file when its context is nearly full.

Registered in settings.json on UserPromptSubmit and PostToolUse. The hook payload on
stdin carries session_id and transcript_path. The context size is the last assistant
message's usage (input + cache_creation + cache_read), the same figure the harness
bills for the next request. When it reaches THRESHOLD of the session's auto-compact window,
the hook injects an instruction to write ~/.claude/handoffs/<session_id>.md, once per
session (a marker file records the ask).

The window is resolved the way Claude Code resolves it, first match wins: the
CLAUDE_CODE_AUTO_COMPACT_WINDOW environment variable; the autoCompactWindow of the
modelSettings entry for the model that produced the newest assistant message (the model
id is read from the transcript; a dated, [1m], Bedrock or Vertex spelling matches its
canonical key); the top-level autoCompactWindow in settings.json; DEFAULT_WINDOW. A value
of "auto" means Claude Code picks the window internally, which this hook cannot read, so
the hook stays silent for it instead of guessing. Only the user-level settings.json is
read, so a project settings file that sets a different window is not seen.

It only advises: it never blocks a call, and any error leaves the call untouched.
"""
import json
import os
import re
import sys

THRESHOLD = 0.65  # early enough to write a handoff before the window auto-compacts
DEFAULT_WINDOW = 200_000
TAIL_BYTES = 512 * 1024

CONFIG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
HANDOFFS = os.path.join(CONFIG, "handoffs")


def tokens(text):
    """Token count from "150000", "150k" or "1m"; None when it is not one."""
    t = str(text).strip().lower()
    scale = {"k": 1_000, "m": 1_000_000}.get(t[-1:], 1)
    try:
        return int(float(t[:-1] if scale > 1 else t) * scale)
    except ValueError:
        return None


def canonical(model):
    """Model id without a [1m] tag, Bedrock/Vertex prefix or version suffix, or a date suffix."""
    m = str(model).strip().lower().replace("[1m]", "")
    m = m.split("anthropic.")[-1]
    m = re.sub(r"-v\d+:\d+$", "", m)
    return re.sub(r"[-@]\d{8}$", "", m)


def configured(value):
    """(window, True) for a configured value; (None, True) for "auto"; (None, False) when unusable."""
    if str(value).strip().lower() == "auto":
        return None, True
    n = tokens(value)
    return (n, True) if n else (None, False)


def window(model=None):
    """The session's auto-compact window in tokens, or None when it is "auto" (not readable here)."""
    env = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "")
    value, usable = configured(env) if env.strip() else (None, False)
    if usable:
        return value
    try:
        with open(os.path.join(CONFIG, "settings.json")) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        return DEFAULT_WINDOW
    per_model = settings.get("modelSettings")
    for key, entry in (per_model.items() if isinstance(per_model, dict) else ()):
        if model and canonical(key) == canonical(model) and isinstance(entry, dict) \
                and "autoCompactWindow" in entry:
            value, usable = configured(entry["autoCompactWindow"])
            if usable:
                return value
    if "autoCompactWindow" in settings:
        value, usable = configured(settings["autoCompactWindow"])
        if usable:
            return value
    return DEFAULT_WINDOW


def context_tokens(transcript_path):
    """(context size, model id) of the newest assistant message in the transcript, or None."""
    with open(transcript_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(tail):
        try:
            msg = json.loads(line).get("message") or {}
        except ValueError:
            continue
        usage = msg.get("usage")
        if msg.get("role") == "assistant" and isinstance(usage, dict):
            return (usage.get("input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0)), msg.get("model")
    return None


def main():
    payload = json.load(sys.stdin)
    session = payload["session_id"]
    measured = context_tokens(payload["transcript_path"])
    if measured is None:
        return
    used, model = measured
    win = window(model)
    if win is None or used < THRESHOLD * win:
        return
    os.makedirs(HANDOFFS, exist_ok=True)
    marker = os.path.join(HANDOFFS, f".asked-{session}")
    if os.path.exists(marker):
        return
    open(marker, "w").close()
    path = os.path.join(HANDOFFS, f"{session}.md")
    pct = round(100 * used / win)
    event = payload.get("hook_event_name", "UserPromptSubmit")
    instruction = (
        f"CONTEXT NEARLY FULL: this session is at {used:,} tokens, {pct}% of its "
        f"{win:,}-token window. Before anything else, write a handoff file at {path} so "
        "the operator can /clear and continue cold from it. It must stand alone: the "
        "goal and who asked for it; what is done (with paths, commands and results); what "
        "is pending, in order; decisions made and why; facts a fresh session cannot "
        "re-derive cheaply (ids, hosts, branches, open peer sessions); and the exact next "
        "command. Leave out transcripts and superseded attempts. Then tell the operator, "
        "in your reply, that the handoff is written, give its path, and that they can run "
        "/clear and tell the new session to read it."
    )
    print(json.dumps({
        "systemMessage": f"Context at {pct}%: asking the session to write {path}",
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": instruction},
    }))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
