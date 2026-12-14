#!/usr/bin/env python3
"""Tell the operator, on the desktop, each time the load guard raises an alert (~/.claude/CLAUDE.md, "Check the load
before heavy work").
It runs continuously as a background service, not under a session's Monitor tool.

Run by the user service ~/.claude/systemd/loadalarm-notify.service. It follows ~/.local/state/loadguard/signals.jsonl
(the append-only facts that loadalarm.py writes) from the end of the file as it is when the service starts, and sends
one desktop notification for:
  * an "alert" fact          : the guard held a call and which limit was passed (critical);
  * a "launched" fact        : the investigation session was started (normal), or could not be started (critical).
Nothing else is shown, and nothing is written: the facts are only read.

This is deliberately NOT `loadalarm.py watch`. The guard's rule (loadalarm.py, next_actions and watcher_pids) takes a
running `loadalarm.py watch` process to mean the coordinator session is reading the alerts, and then holds back the
immediate investigation session. This program reaches the operator, who cannot investigate or acknowledge an alert
(only a session can, by writing the ack file), so it must not count as that reader; its command line does not end in
`loadalarm.py watch`, so it does not.

Usage: loadalarm-notify.py [STATE_DIR]   (STATE_DIR defaults to ~/.local/state/loadguard; the tests pass their own)
"""
import json
import os
import subprocess
import sys
import time

STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "state", "loadguard")
POLL = 1.0
MAX_TEXT = 300  # a field another session or a fact file supplied is cut to this, so no field can fill the screen


def clean(value, limit=MAX_TEXT):
    """A fact's field as plain one-line text: no control characters, no markup (the notification daemon renders
    &, < and > as markup), at most `limit` characters."""
    text = value if isinstance(value, str) else json.dumps(value)
    text = "".join(c if c.isprintable() else " " for c in text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text[:limit]


def notification(fact):
    """(urgency, title, body) for a fact, or None for a fact the operator is not told about. A pure function."""
    kind = fact.get("kind")
    if kind == "alert":
        at = time.strftime("%H:%M:%S", time.localtime(fact["t"])) if isinstance(fact.get("t"), (int, float)) else "?"
        over = "; ".join(str(o) for o in fact.get("over") or [])
        body = (f"{clean(over, 400)}. A {clean(fact.get('tool'), 40)} call from session "
                f"{clean(str(fact.get('session') or 'unknown')[:8], 8)} in {clean(fact.get('cwd'), 100)} was held. "
                f"Alert {clean(fact.get('id'), 20)} at {at}.")
        return "critical", "Load guard alert", body
    if kind == "launched":
        alert = clean(fact.get("alert"), 20)
        if fact.get("exit") == 0:
            return "normal", "Load guard: investigation started", (
                f"Alert {alert}: session {clean(fact.get('session'), 20)} is investigating.")
        if fact.get("exit") is None and fact.get("session") is None:
            return None  # the alert was acknowledged while the launcher waited: nothing failed
        return "critical", "Load guard: investigation did not start", (
            f"Alert {alert}: exit {clean(fact.get('exit'), 20)}: {clean(fact.get('output'), 300)}")
    return None


def send(urgency, title, body):
    """Show one desktop notification. Returns notify-send's exit status (not raised on: the next fact is still due)."""
    try:
        return subprocess.run(["notify-send", "--app-name=load-guard", f"--urgency={urgency}", title, body],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode
    except (OSError, subprocess.SubprocessError) as e:
        print(f"loadalarm-notify: notify-send failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return 1


def follow(path, poll=POLL, stop=lambda: False):
    """Yield each complete JSON-object fact appended to `path` from now on (a line that is not a JSON object is skipped).
    The file is created if absent, and read from its end as it is now."""
    open(path, "a").close()
    with open(path) as f:
        f.seek(0, os.SEEK_END)
        pending = ""
        while not stop():
            chunk = f.read()
            if not chunk:
                time.sleep(poll)
                continue
            pending += chunk
            *lines, pending = pending.split("\n")
            for line in lines:
                try:
                    fact = json.loads(line)
                except ValueError:
                    continue
                if isinstance(fact, dict):
                    yield fact


def main(state_dir=STATE_DIR, deliver=send, poll=POLL, stop=lambda: False):
    os.makedirs(state_dir, exist_ok=True)
    for fact in follow(os.path.join(state_dir, "signals.jsonl"), poll, stop):
        try:
            shown = notification(fact)
        except Exception as e:  # a malformed fact never ends the service
            print(f"loadalarm-notify: a {type(fact.get('kind')).__name__} fact could not be shown: {type(e).__name__}",
                  file=sys.stderr, flush=True)
            continue
        if shown:
            deliver(*shown)


if __name__ == "__main__":
    if len(sys.argv) > 2:
        print("usage: loadalarm-notify.py [STATE_DIR]", file=sys.stderr)
        sys.exit(2)
    try:
        main(sys.argv[1] if len(sys.argv) == 2 else STATE_DIR)
    except KeyboardInterrupt:
        pass
