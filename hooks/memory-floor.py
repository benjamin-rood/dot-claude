#!/usr/bin/env python3
"""The memory and load limits, for Claude Code tool calls (~/.claude/CLAUDE.md, "Check the load before heavy work").

Registered in settings.json as a PreToolUse hook for the tools in STARTS_WORK. While the machine is
past a limit in loadstate.LIMITS (memory available under 4 GiB; memory pressure at 20% while under
8 GiB is available; CPU pressure over the last minute at 10%; 5-minute load at 3 times the hardware
threads as a backstop), a call to a tool that starts work (a command, a background
monitor, a subagent, a workflow) is put to the operator as a permission prompt carrying the numbers
instead of running. Reading, searching, writing a file and reaching the operator carry on. Unlike
disk-floor.py this gates dispatching a subagent: that is the call that multiplies the load. A
subagent's own Bash calls pass through the hook as well.

Deliberately not gated: SendMessage (resuming a stopped subagent: that agent's own tool calls are
gated one by one, and reaching a peer or the operator must carry on under pressure), Skill, MCP tools,
and ScheduleWakeup / CronCreate / RemoteTrigger (the work they start runs later as gated tool calls,
or elsewhere). During a breach, remediation by command (killing a process, stopping a model server) is held like
any other command and goes to the operator's yes; the prompt carries the numbers.

Exempt: a Bash call that is nothing but `~/.claude/bin/load-check` with the flags it defines. Looking
at the load is how a session decides what to do under it, and it must not be the thing that waits for
a yes. The command string must be exactly that: this user's home, one command, no other shell syntax.

Alarm: after the decision is printed, each call the hook holds is also handed to loadalarm.on_hold_bounded, which
records it under ~/.local/state/loadguard/, tells the coordinator session (a Monitor running `loadalarm.py watch`),
and, if no watcher is running or an alert is unacknowledged for 5 minutes, launches a `claude --bg` investigation
session that follows load-investigation-brief.md. The alarm cannot change the decision or the exit code, and gives up
after a few seconds (loadalarm.BOUND), well inside this hook's 10-second timeout in settings.json.

Fails open: if the state cannot be measured (not Linux, no /proc) or the hook errors, the call runs.
Processes a session has already started are not tool calls; they are the kernel's and systemd-oomd's
to contain.

Why: a kernel out-of-memory abort takes a session with it, so a session should check RAM, swap, GPU and
CPU load before a heavy job; this hook makes that a mechanism, not a rule.
"""
import json
import os
import re
import shlex
import sys

# The tools that start work. Unlike disk-floor.py's list, these are the ones that start a process
# or an agent, not the ones that write a file.
STARTS_WORK = {"Bash", "Monitor", "Agent", "Task", "Workflow"}


def load_check_pattern(home):
    r"""The one command string that is exempt. Horizontal whitespace only ([ \t], never \s: a newline
    would start a second command), this user's home only (the given home escaped, never a pattern:
    /home/;cmd;/ would match one), and only the flags load-check defines. \Z, not $: $ also matches
    before a trailing newline, which is allowed once and no more. `~` expands to the home inside the
    shell without word splitting, so it is always safe; the home written out and `$HOME` are
    unquoted words, so they are accepted only when the home needs no quoting (no space, `;`, `$`,
    glob or backslash), else bash would split them into other commands."""
    homes = ["~"] + ([r"\$HOME", re.escape(home)] if home and shlex.quote(home) == home else [])
    return re.compile(r"[ \t]*(?:" + "|".join(homes) + r")/\.claude/bin/load-check"
                      r"(?:[ \t]+--(?:brief|json))*[ \t]*\n?\Z")


LOAD_CHECK = load_check_pattern(os.path.expanduser("~"))


def culprits(busiest, memory):
    """The sentence naming what is using the machine: the programs using the most CPU and the most memory
    at the moment of the call, so that whoever answers the prompt knows who caused the breach."""
    parts = []
    if busiest:
        parts.append("Using the CPU right now: " + ", ".join(
            f"{p['name']} ({p['cores']:.1f} of the threads, {p['procs']} process{'es' if p['procs'] != 1 else ''})"
            for p in busiest) + ".")
    if memory:
        parts.append("Using the most memory: " + ", ".join(
            f"{p['name']} ({(p['resident'] + p['swapped']) / 1024**3:.1f} GiB, {p['procs']} "
            f"process{'es' if p['procs'] != 1 else ''})" for p in memory) + ".")
    return " ".join(parts)


def decision(tool, command, over, busiest=None, memory=None):
    """The hook's output for a tool call given the sentences for the limits passed, or None to let it run.
    `busiest` and `memory` are loadstate.busiest_processes() and top_processes() (the causes), if known."""
    if tool not in STARTS_WORK or not over:
        return None
    if tool == "Bash" and isinstance(command, str) and LOAD_CHECK.match(command):
        return None
    reason = (
        "HELD BY THE LOAD GUARD (a hold, not an error): the machine is past a limit, and starting more work now "
        "adds to it. Why: " + "; ".join(over) + ". " + culprits(busiest, memory) + " "
        "Before approving, run ~/.claude/bin/load-check --brief: the numbers above are from the moment of this "
        "call, and a held call stays held after the load falls, so if it now says OK the hold is stale and "
        "approving is safe; if it still says OVER, wait or size the job to what is free. "
        "The operator's yes is needed either way; tell the operator what you were starting. "
        "(~/.claude/CLAUDE.md, 'Check the load before heavy work'.)"
    )
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }}


def main():
    try:
        event = json.load(sys.stdin)
        tool = event.get("tool_name")
        if tool not in STARTS_WORK:
            return 0
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # also under python3 -I or -P
        import loadstate
        state = loadstate.gate_state()
        if state is None:
            return 0
        tool_input = event.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        over = loadstate.breaches(state)
        out = decision(tool, command, over)
        if out:  # the causes are measured only for a call that is held (not for the exempt load-check)
            try:
                out = decision(tool, command, over, loadstate.busiest_processes(), loadstate.top_processes(3))
            except Exception as e:  # a missing cause must never turn the hold into a pass
                print(f"memory-floor: causes: {e}", file=sys.stderr)
    except Exception as e:
        print(f"memory-floor: {e}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out), flush=True)  # the decision first: nothing the alarm does can delay or change it
        try:  # then tell the coordinator, or start an investigation (loadalarm.py), within a few seconds
            import loadalarm
            loadalarm.on_hold_bounded(event, over)
        except Exception as e:
            print(f"memory-floor: alarm: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
