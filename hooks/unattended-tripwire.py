#!/usr/bin/env python3
"""The unattended cost tripwire (~/.claude/CLAUDE.md, "Unattended work: outcome first, bounded loops").

Registered as a PreToolUse hook matching every tool. Ten hours after the operator last sent a
message, every tool call in that session — the main thread's and every subagent's — is refused
until the operator sends another; the refusal tells the session to stop and report what has been
spent, what exists, and why the outcome has not arrived.

"When the operator last spoke" is read from the session's own transcript, not kept in a state file:
the last "user" entry that is the operator's — origin kind "human" (typed or queued mid-turn); a
slash command or `!` shell command, which carry no origin; or the operator's answer to an
AskUserQuestion, the one tool still allowed past the limit. Turns Claude Code starts itself — a
background agent reporting back (origin kind "peer"), a task notification, a harness notice
(isMeta), a compaction summary, a /loop re-fire — do not reset it. Inside a subagent, transcript_path is still the main
session's transcript, so subagents run on the operator's clock too.

If no operator message can be found (an unreadable transcript, or a format without origin
markers), the hook allows the call: it refuses only on evidence.

Why a hook: a rule in prose can be ignored; this does not
depend on the session remembering the rule.
"""
import json
import os
import sys
from datetime import datetime, timezone

LIMIT_SECONDS = 10 * 60 * 60  # long enough for an overnight run to make progress, short enough to bound its cost
# Still allowed once the limit has passed: the tools that reach the operator.
REACHES_OPERATOR = {"AskUserQuestion", "PushNotification", "SendUserFile", "ReadNotifications"}
DISPATCHES = {"Agent", "Task", "Workflow", "SendMessage"}
CHUNK = 1 << 16


def lines_backwards(path):
    """Yield the file's lines last to first, reading from the end in chunks."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos, rest = f.tell(), b""
        while pos > 0:
            step = min(CHUNK, pos)
            pos -= step
            f.seek(pos)
            parts = (f.read(step) + rest).split(b"\n")
            rest = parts[0]
            for line in reversed(parts[1:]):
                if line.strip():
                    yield line
        if rest.strip():
            yield rest


def operator_spoke(entry):
    """True when a transcript entry is the operator's own message."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isCompactSummary"):
        return False
    origin = entry.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    answer = entry.get("toolUseResult")
    if isinstance(answer, dict) and "questions" in answer:
        return True  # the operator's answer to AskUserQuestion
    content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
    if isinstance(content, str):
        text = content.lstrip()
        if text.startswith("<command-name>"):
            return not text.startswith("<command-name>/loop<")  # a /loop re-fire is not the operator
        return text.startswith("<bash-input>")
    return False


def since_operator(path):
    """(seconds since the operator's last message, dispatch calls since it) or None if not found."""
    dispatches = 0
    for raw in lines_backwards(path):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "assistant":
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in DISPATCHES:
                    dispatches += 1
        elif operator_spoke(entry):
            stamp = entry.get("timestamp")
            if not isinstance(stamp, str) or not stamp:
                return None
            spoke = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if spoke.tzinfo is None:
                spoke = spoke.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - spoke).total_seconds(), dispatches
    return None


def main():
    # A hook error would surface as noise on every tool call; any input this cannot read is
    # no evidence, and with no evidence the call is allowed.
    try:
        payload = json.load(sys.stdin)
        tool = payload.get("tool_name")
        if not isinstance(tool, str) or tool in REACHES_OPERATOR:
            return 0
        path = payload.get("transcript_path")
        found = since_operator(path) if isinstance(path, str) and path else None
    except Exception:
        return 0
    if found is None or found[0] <= LIMIT_SECONDS:
        return 0

    elapsed, dispatches = found
    hours, minutes = int(elapsed // 3600), int(elapsed % 3600 // 60)
    reason = (
        f"Unattended cost tripwire: the operator last sent a message {hours} h {minutes} min ago, "
        f"and {dispatches} dispatch calls (Agent, Task, Workflow, SendMessage) have been made since. {LIMIT_SECONDS // 3600} hours is the limit "
        "(~/.claude/CLAUDE.md, 'Unattended work: outcome first, bounded loops'). Stop now: make no "
        "further tool calls, and end the turn with a report, in full, of what has been spent (time, "
        "agents dispatched), what exists that the operator can see and use, and why the outcome has "
        "not arrived. Every tool call stays refused until the operator sends a message."
    )
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
