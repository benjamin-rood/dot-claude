#!/usr/bin/env python3
"""The disk floors, for Claude Code tool calls (~/.claude/CLAUDE.md, "Never fill the disk").

Registered as a PreToolUse hook matching every tool. While any filesystem in diskspace.FLOORS has
less room than its floor (20 GiB on /, 2 GiB of the user's quota on /tmp), every call to a tool
that writes to local disk or runs a command is put to the operator as a permission prompt instead
of running. Reading, searching and reaching the operator carry on, so a session can still diagnose
and report; anything that would write waits for the operator's yes, and that yes is the same
approval a deletion to free space needs anyway. A subagent's tool calls pass through this hook too,
so dispatching one is not gated here.

Processes that sessions have already started are not tool calls; disk-watchdog.py pauses those.

Why: a full disk stops every session at once, and a rule in prose did not keep space free; a mechanism does.
"""
import json
import os
import sys

# The tools that write to local disk or run a command. EnterWorktree writes a checkout. The
# watchdog exempts what runs on a prompt from this hook, so a tool missing here is unguarded twice.
WRITES = {"Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "Monitor", "EnterWorktree"}


def short(floors, measure):
    """[(path, room, floor)] for each filesystem below its floor. A filesystem that cannot be
    measured is reported on stderr and judged above its floor; the others are still judged."""
    below = []
    for f in floors:
        try:
            r = measure(f["path"])
        except Exception as e:
            print(f"disk-floor: cannot measure {f['path']}: {e}", file=sys.stderr)
            continue
        if r < f["floor"]:
            below.append((f["path"], r, f["floor"]))
    return below


def gib(n):
    return f"{n / 1024**3:.1f} GiB"


def decision(tool, below):
    """The hook's output for a tool call, given the filesystems below their floors, or None to let it run."""
    if tool not in WRITES or not below:
        return None
    where = "; ".join(f"{path} has {gib(r)} of room, below its {gib(floor)} floor" for path, r, floor in below)
    reason = (
        f"Disk floor: {where} (~/.claude/CLAUDE.md, 'Never fill the disk'). This call needs the "
        "operator's yes. Make no further writes; report to the operator what you were writing and "
        "how much, and what could be freed."
    )
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }}


def main():
    # A hook error would surface as noise on every tool call; input this cannot read lets the
    # call through, and the watchdog still holds the floors.
    try:
        tool = json.load(sys.stdin).get("tool_name")
        if tool not in WRITES:
            return 0
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # also under python3 -I or -P
        from diskspace import FLOORS, room
        out = decision(tool, short(FLOORS, room))
    except Exception as e:
        print(f"disk-floor: {e}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
