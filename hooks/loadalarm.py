#!/usr/bin/env python3
"""Tell the coordinator session when the load guard holds a call, and start an investigation if it cannot be reached
(~/.claude/CLAUDE.md, "Check the load before heavy work").

memory-floor.py calls on_hold_bounded() each time it holds a call. Plain facts are kept, append-only, under
~/.local/state/loadguard/ (a fact is never rewritten; a later fact supersedes an earlier one by being later):

  holds.jsonl     one line per held call: when, which tool, which session, where, which limits.
  signals.jsonl   the decisions: an "alert" (the coordinator is to be told), a "launch" (an investigation session is
                  to be started), a "launching" (a launcher has taken the alert), and a "launched" (what `claude
                  --bg` answered: its exit status, the new session's id, or why it could not be started).
  ack/<alert id>  an empty file the coordinator writes to say it has taken the alert; its existence is the fact.

The decision is one pure function of those facts and the clock, next_actions(): what is due now.
  * No alert in the last 15 minutes: alert. The alert is a line on the standard output of `loadalarm.py watch`, which the
    coordinator session runs under its Monitor tool, so it reaches that session. If no such watcher process is running
    the coordinator cannot be reached, and an investigation session is launched at once.
  * An alert nobody acknowledged within 5 minutes (a watcher was running, but the session was busy, blocked, stopped
    or gone): launch an investigation session, once for that alert. This needs no further held call: raising an alert
    that is not launched for at once also starts a timer (`loadalarm.py escalate ALERT_ID`) that makes the same
    decision 5 minutes later, because when every session is waiting on a prompt no further call is ever held. A held
    call arriving after the 15-minute cooldown also launches for the old unanswered alert.
  * At most one launch decision an hour, whatever else is due. A launch decision that never produced a result (its
    launcher was killed) stops counting after LAUNCH_STALE, so one dead launcher cannot silence the next hour.
  * A fact stamped more than SKEW seconds in the future (written before the clock stepped back) is treated as old.
  * `launch` claims its alert with a "launching" fact under the lock, so two launchers for one alert (systemd-run
    slow, then the detached fallback) start one session. It re-reads the acknowledgements just before starting.
  * Holds that come from an investigation session itself (its session id begins with the 8-hex id recorded in its
    "launched" fact) are recorded as holds and raise nothing: the investigation is not told about its own
    investigation. A hold made in the instant before the launcher has written that fact is not recognised; it falls
    inside the alert's cooldown, so it raises nothing either. (`claude --bg` ignores --session-id and the background
    daemon passes no environment on, so the printed id is the only handle.)
The launched session is `claude --bg` with a brief (hooks/load-investigation-brief.md): it investigates and writes a
record, and touches no other session. The launcher waits for the limits to clear first, up to 30 minutes, because
starting a Claude Code session (about half a GiB) while memory is exhausted would add to the problem. It runs as a
transient systemd user service in app.slice (so it is not a child of the Claude session whose call was held, and
nothing that acts on app.slice's pressure sees it), or, if systemd-run is not usable, as a detached process.

Never changes the guard's decision or exit code, and is bounded: memory-floor.py prints the decision first, then calls
on_hold_bounded(), which gives up after BOUND seconds (the lock on the facts file is waited for at most LOCK_WAIT
seconds), so a slow or stuck alarm cannot make the hook time out. Any error here is reported on stderr and ignored.
Run as a program: `loadalarm.py watch` (print alerts as they happen), `loadalarm.py launch ALERT_ID` and
`loadalarm.py escalate ALERT_ID` (both started by the hook).
"""
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
WORK = HOME  # where an investigation session starts
STATE_DIR = os.path.join(HOME, ".local", "state", "loadguard")
BRIEF = os.path.join(HERE, "load-investigation-brief.md")

COOLDOWN = 15 * 60      # one alert per episode of holds
ACK_WAIT = 5 * 60       # an alert unacknowledged this long means the coordinator was not reached
LAUNCH_GAP = 60 * 60    # at most one investigation session an hour
CLEAR_WAIT = 30 * 60    # the launcher waits this long for the limits to clear before starting anyway
LOCK_WAIT = 1.0         # seconds on_hold waits for the lock on signals.jsonl before it only records the hold
BOUND = 4               # seconds on_hold_bounded lets the whole alarm take (the hook's own timeout is 10)
SPAWN_WAIT = 2          # seconds the hook waits for systemd-run to accept the launcher
SKEW = 5                # seconds a fact may be stamped ahead of the clock before it is taken to predate a clock step
LAUNCH_STALE = CLEAR_WAIT + 10 * 60  # a launch decision with no result by then (wait, start, slack) has died


class LockTimeout(Exception):
    """The lock on a facts file was not got in time."""


def parse_facts(data):
    """The JSON objects in the bytes of a log, in order. The last line counts only if it ends in a newline (a writer
    always ends its line, so one that does not is a write cut short); unparseable and non-object lines are skipped."""
    facts = []
    for line in data.split(b"\n")[:-1]:
        try:
            fact = json.loads(line)
        except ValueError:
            continue
        if isinstance(fact, dict):
            facts.append(fact)
    return facts


def read_facts(path):
    try:
        with open(path, "rb") as f:
            return parse_facts(f.read())
    except OSError:
        return []


def read_all(fd):
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


@contextlib.contextmanager
def locked(path, timeout=LOCK_WAIT):
    """Open path for appending and read, hold an exclusive lock on it (waiting at most timeout seconds, else
    LockTimeout), and yield the descriptor. The lock goes when the descriptor closes."""
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(path)
                time.sleep(0.01)
        yield fd
    finally:
        os.close(fd)


def write_facts(fd, existing, facts):
    """Append facts in one write. If what is already there does not end in a newline (an earlier write was cut
    short), a newline goes first, so the cut line stays one broken line and cannot swallow the first new fact."""
    data = b"".join((json.dumps(f) + "\n").encode() for f in facts)
    if existing and not existing.endswith(b"\n"):
        data = b"\n" + data
    os.write(fd, data)


def append_fact(path, fact, timeout=LOCK_WAIT):
    """Append one fact under the lock; if the lock cannot be got, append it without."""
    try:
        with locked(path, timeout) as fd:
            write_facts(fd, read_all(fd), [fact])
    except LockTimeout:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(fact) + "\n").encode())
        finally:
            os.close(fd)


def is_unanswered(alert, launches, acked):
    """An alert is answered when it is acknowledged or a launch was decided for it."""
    return alert["id"] not in acked and not any(l.get("alert") == alert["id"] for l in launches)


def next_actions(signals, now, watcher_alive, acked):
    """What is due now: [], ["alert"], ["alert", "launch"] or ["launch"], from the decisions so far (signals), the
    time, whether a watcher process is running (a bool, or a function called only if the answer is needed) and the
    set of acknowledged alert ids. A pure function (given a pure watcher_alive)."""
    alerts = [s for s in signals if s.get("kind") == "alert"]
    launches = [s for s in signals if s.get("kind") == "launch"]
    last_alert = alerts[-1] if alerts else None

    def age(t):
        # A fact stamped later than now by more than SKEW was written before the clock stepped back: it is old, not
        # recent, or one wrong clock reading would silence the alarm until the clock caught up. Within SKEW it is just
        # now (writers on different processes sample the clock a moment apart).
        d = now - t
        return float("inf") if d < -SKEW else max(0.0, d)
    resulted = {s.get("alert") for s in signals if s.get("kind") == "launched"}
    # a launch decision with no result after LAUNCH_STALE has died (the launcher was killed): it does not hold the gap
    counted = [l for l in launches if l.get("alert") in resulted or age(l["t"]) < LAUNCH_STALE]
    may_launch = not counted or age(counted[-1]["t"]) >= LAUNCH_GAP
    unanswered = last_alert is not None and is_unanswered(last_alert, launches, acked)
    if last_alert is None or age(last_alert["t"]) >= COOLDOWN:
        # a new alert; and a launch if the coordinator cannot be reached or left the previous alert unanswered
        wants_launch = may_launch and (unanswered or not (watcher_alive() if callable(watcher_alive) else watcher_alive))
        return ["alert"] + (["launch"] if wants_launch else [])
    if unanswered and age(last_alert["t"]) >= ACK_WAIT and may_launch:
        return ["launch"]
    return []


def watcher_pids(proc="/proc", me=None):
    """The pids of other processes running `loadalarm.py watch`: a python program whose last two arguments are a path
    ending in loadalarm.py and `watch` (the coordinator's Monitor). A shell whose command line merely contains that
    text does not count."""
    me = str(os.getpid()) if me is None else str(me)
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit() and p != me]
    except OSError:
        return []
    found = []
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if args and args[-1] == b"":
            args.pop()
        if (len(args) >= 3 and os.path.basename(args[0]).startswith(b"python")
                and os.path.basename(args[-2]) == b"loadalarm.py" and args[-1] == b"watch"):
            found.append(int(pid))
    return found


def watcher_running():
    return bool(watcher_pids())


def acked_ids(state_dir):
    """The alert ids that have an acknowledgement file (a name of ASCII digits only)."""
    try:
        return {int(n) for n in os.listdir(os.path.join(state_dir, "ack")) if n.isascii() and n.isdigit()}
    except OSError:
        return set()


def start_service(mode, alert_id, state_dir):
    """Start `loadalarm.py MODE ALERT_ID` apart from the hook, which returns at once: as a transient systemd user
    service in app.slice, or, if that cannot be started, as a detached process. Raises if neither can.
    KillMode=process: `claude --bg` may start the background daemon from inside this service, and the default
    (kill everything in the service's cgroup when the main process exits) would kill the daemon and with it the
    session just started. A duplicate start (systemd-run slow, then the fallback) is harmless: launch() claims the alert."""
    cmd = [sys.executable, "-I", os.path.abspath(__file__), mode, str(alert_id)]
    log = os.path.join(state_dir, "launcher.log")
    try:
        done = subprocess.run(
            ["systemd-run", "--user", "--no-block", "--collect", "--quiet", f"--unit=loadalarm-{mode}-{alert_id}",
             "--slice=app.slice", f"--working-directory={WORK}", f"--setenv=PATH={os.environ.get('PATH', '')}",
             "-p", "KillMode=process", "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}",
             "--", *cmd],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=SPAWN_WAIT)
        if done.returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    spawn_detached(cmd, log)


def start_launcher(alert_id, state_dir):
    start_service("launch", alert_id, state_dir)


def start_escalator(alert_id, state_dir):
    """The timer for an alert nobody has answered: `loadalarm.py escalate ALERT_ID` sleeps ACK_WAIT, then launches
    an investigation if the alert is still unacknowledged. Without it the 5-minute rule would need another held call
    to be noticed, and when every session is waiting on a prompt none comes."""
    start_service("escalate", alert_id, state_dir)


def claimed(signals, alert_id):
    """True if a launcher has already taken this alert (it wrote "launching") or has finished with it ("launched"
    with a result; the hook's own "could not start the launcher" fact has exit None and claims nothing)."""
    return any(s.get("alert") == alert_id and (s.get("kind") == "launching"
                                              or (s.get("kind") == "launched" and s.get("exit") is not None))
               for s in signals)


def spawn_detached(cmd, log):
    """Run cmd in a session of its own with its output appended to log; the caller does not wait for it."""
    with open(log, "ab") as out:
        subprocess.Popen(cmd, cwd=WORK, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def is_investigation(session, signals):
    """True if this hold comes from an investigation session this alarm started: a session id that begins with the
    8-hex id `claude --bg` printed, which the "launched" fact records. (An environment variable cannot carry this:
    measured: the background daemon does not pass the launcher's environment on to the session.)"""
    if not isinstance(session, str) or not session:
        return False
    return any(isinstance(s.get("session"), str) and s["session"] and session.startswith(s["session"])
               for s in signals if s.get("kind") == "launched")


def _decide(state_dir, *, session, tool, cwd, over, now, watcher_alive, lock_timeout, escalation=False):
    """Under the lock on signals.jsonl, read the decisions, work out what is due and record it together, so parallel
    holds cannot both launch. Returns (actions, alert id). A hold from an investigation session is answered ([], None);
    so is an escalation that finds a new alert due (the next hold raises that). Raises LockTimeout."""
    with locked(os.path.join(state_dir, "signals.jsonl"), lock_timeout) as fd:
        existing = read_all(fd)
        signals = parse_facts(existing)
        if not escalation and is_investigation(session, signals):
            return [], None
        decided = time.time() if now is None else now  # after the lock, so facts are written in time order
        alerts = [s for s in signals if s.get("kind") == "alert"]
        launches = [s for s in signals if s.get("kind") == "launch"]
        acked = acked_ids(state_dir)
        acts = next_actions(signals, decided, watcher_alive, acked)
        if escalation and "alert" in acts:
            return [], None
        alert_id = max([int(decided * 1000)] + [a["id"] + 1 for a in alerts])
        if "alert" not in acts and alerts:
            alert_id = alerts[-1]["id"]
        why = None
        if "launch" in acts:
            unanswered = bool(alerts) and is_unanswered(alerts[-1], launches, acked)
            why = "alert not acknowledged" if unanswered else "no watcher running"
        facts = []
        for act in acts:
            if act == "alert":
                facts.append({"t": decided, "kind": "alert", "id": alert_id, "over": over, "tool": tool,
                              "session": session, "cwd": cwd})
            else:
                facts.append({"t": decided, "kind": "launch", "alert": alert_id, "why": why})
        if facts:
            write_facts(fd, existing, facts)
    return acts, alert_id


def _start_or_record(starter, alert_id, state_dir):
    """Run starter(alert_id, state_dir). If it fails, or the alarm clock interrupts it, record that as a "launched"
    fact with no exit status (so the failure is visible and the hour's gap is not held by a launcher that never ran);
    an interruption is then raised again."""
    try:
        starter(alert_id, state_dir)
    except BaseException as e:
        append_fact(os.path.join(state_dir, "signals.jsonl"),
                    {"t": time.time(), "kind": "launched", "alert": alert_id, "exit": None, "session": None,
                     "output": f"could not start the launcher: {type(e).__name__}: {e}"[-500:]})
        if not isinstance(e, Exception):
            raise


def on_hold(event, over, *, now=None, state_dir=STATE_DIR, watcher_alive=watcher_running, start=start_launcher,
            escalate_start=start_escalator, lock_timeout=LOCK_WAIT):
    """Record a held call and carry out whatever next_actions says is due. Returns the actions taken. A new alert that
    is not launched for at once gets a timer (escalate_start) that launches if nobody has answered it in ACK_WAIT."""
    os.makedirs(os.path.join(state_dir, "ack"), exist_ok=True)
    session = event.get("session_id")
    hold = {"t": time.time() if now is None else now, "kind": "hold", "tool": event.get("tool_name"),
            "session": session, "cwd": event.get("cwd"), "over": over}
    fd = os.open(os.path.join(state_dir, "holds.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(hold) + "\n").encode())
    finally:
        os.close(fd)
    try:
        acts, alert_id = _decide(state_dir, session=session, tool=hold["tool"], cwd=hold["cwd"], over=over, now=now,
                                 watcher_alive=watcher_alive, lock_timeout=lock_timeout)
    except LockTimeout:
        return []  # the hold is recorded; another hold has the lock and is deciding
    if "launch" in acts:
        _start_or_record(start, alert_id, state_dir)
    elif "alert" in acts:
        _start_or_record(escalate_start, alert_id, state_dir)
    return acts


def escalate(alert_id, state_dir=STATE_DIR, *, wait=ACK_WAIT, sleep=time.sleep, now=None, start=None,
             lock_timeout=10.0):
    """The timer started with an alert: after `wait`, launch an investigation if the alert is still unacknowledged
    and unanswered. Same decision as a hold would make (next_actions), taken at the later time. Returns the actions."""
    sleep(wait)
    os.makedirs(os.path.join(state_dir, "ack"), exist_ok=True)
    try:
        acts, due_id = _decide(state_dir, session=None, tool=None, cwd=None, over=[], now=now,
                               watcher_alive=lambda: True, lock_timeout=lock_timeout, escalation=True)
    except LockTimeout:
        return []
    if "launch" in acts:
        (start or launch)(due_id, state_dir)
    return acts


class _Expired(BaseException):
    """Raised by the alarm clock; a BaseException so that no `except Exception` inside the alarm swallows it."""


def on_hold_bounded(event, over, seconds=BOUND):
    """on_hold(event, over), given up after `seconds` (raises TimeoutError). Main thread only (it uses SIGALRM)."""
    def expire(signum, frame):
        raise _Expired()
    old = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        return on_hold(event, over)  # looked up now, so a test can replace it
    except _Expired:
        raise TimeoutError(f"the alarm took over {seconds} s and was abandoned") from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def q(value, limit=200):
    """A field another session or a fact file supplied, as a JSON string: no field can add a line or pass for an
    instruction, and none can be long."""
    if value is None or isinstance(value, (bool, int, float)):
        return json.dumps(value)  # a number cannot add a line or pass for an instruction
    return json.dumps((value if isinstance(value, str) else json.dumps(value))[:limit])


def describe(alert, state_dir=STATE_DIR):
    """The line the coordinator reads for an alert fact. Every field is quoted with q(), so none can add a line or
    pass for an instruction (the full values stay in holds.jsonl)."""
    at = time.strftime("%H:%M:%S", time.localtime(alert["t"]))
    over = "; ".join(str(o) for o in alert.get("over") or [])
    ident = int(alert["id"])
    return (f"LOAD GUARD ALERT {ident} at {at}: {q(over, 400)}. "
            f"A {q(alert.get('tool'), 40)} call from session {q(str(alert.get('session') or 'unknown')[:8], 8)} in "
            f"{q(alert.get('cwd'), 100)} was held. "
            f"Investigate (follow ~/.claude/hooks/load-investigation-brief.md), then acknowledge by creating an empty file "
            f"named {ident} in {os.path.join(state_dir, 'ack')}/ (use the Write tool with empty content: a Bash "
            f"touch is itself held by the guard while a limit is passed). Unacknowledged in 5 minutes, an "
            f"investigation session is launched.")


def announce(fact, state_dir):
    """The line to print for a decision fact, or None for a fact the coordinator does not need."""
    kind = fact.get("kind")
    if kind == "alert":
        return describe(fact, state_dir)
    if kind == "launch":
        return (f"LOAD GUARD: investigation session launch decided for alert {q(fact.get('alert'), 20)} "
                f"({q(fact.get('why'), 60)}).")
    if kind == "launched":
        result = (f"started as session {q(fact.get('session'), 20)}" if fact.get("exit") == 0
                  else f"did not start (exit {q(fact.get('exit'), 20)}): {q(fact.get('output'), 300)}")
        return f"LOAD GUARD: investigation session for alert {q(fact.get('alert'), 20)} {result}."
    return None


def watch(state_dir=STATE_DIR, out=sys.stdout, poll=1.0, stop=lambda: False):
    """Print each alert, launch decision and launch result as it is recorded from now on. Runs until stopped. A fact
    that cannot be shown is reported as unreadable and skipped; it never ends the watch."""
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "signals.jsonl")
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
                if not isinstance(fact, dict):
                    continue
                try:
                    text = announce(fact, state_dir)
                except Exception as e:
                    text = f"LOAD GUARD: a {q(fact.get('kind'), 20)} fact could not be shown ({type(e).__name__}); see {path}."
                if text:
                    print(text, file=out, flush=True)


def launch(alert_id, state_dir=STATE_DIR):
    """Claim the alert, wait for the limits to clear (or 30 minutes), then start the investigation session with
    `claude --bg`. Always ends by recording a "launched" fact, whatever happened, except when another launcher has
    already taken this alert (then it does nothing). Returns the exit status (1 if it could not be run)."""
    alert = int(alert_id)
    signals_path = os.path.join(state_dir, "signals.jsonl")
    os.makedirs(state_dir, exist_ok=True)
    try:
        with locked(signals_path, 5.0) as fd:  # the claim: a second launcher for this alert stops here
            existing = read_all(fd)
            if claimed(parse_facts(existing), alert):
                return 0
            write_facts(fd, existing, [{"t": time.time(), "kind": "launching", "alert": alert}])
    except LockTimeout:
        pass  # starting the investigation matters more than a duplicate being impossible
    status, session, output = 1, None, ""
    try:
        sys.path.insert(0, HERE)
        import loadstate
        deadline = time.time() + CLEAR_WAIT
        while time.time() < deadline:
            state = loadstate.gate_state()
            if state is None or not loadstate.breaches(state):
                break
            time.sleep(10)
        if alert in acked_ids(state_dir):  # the coordinator took it while this waited
            append_fact(signals_path, {"t": time.time(), "kind": "launched", "alert": alert, "exit": None,
                                       "session": None, "output": "acknowledged while waiting; no session started"})
            return 0
        stamp = time.strftime("%Y%m%d-%H%M")
        prompt = (f"Load guard alert {alert}. Read {BRIEF} and do exactly what it says. The alerts and holds are in "
                  f"{state_dir}/signals.jsonl and holds.jsonl.")
        done = subprocess.run(["claude", "--bg", "--name", f"load-investigation-{stamp}", "--model", "sonnet",
                               prompt],
                              cwd=WORK if os.path.isdir(WORK) else HOME, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=120)
        status = done.returncode
        full = (done.stdout + done.stderr).strip()
        found = re.search(r"backgrounded\s*·\s*([0-9a-f]{8})", full)  # in the whole output, which may open with notices
        session = found.group(1) if found else None
        output = full[-500:]
    except Exception as e:
        output = f"{type(e).__name__}: {e}"[-500:]
    append_fact(signals_path, {"t": time.time(), "kind": "launched", "alert": alert, "exit": status, "session": session,
                               "output": output})
    return status


def _alert_id_argument():
    arg = sys.argv[2] if len(sys.argv) == 3 else ""
    return arg if arg.isascii() and arg.isdigit() else None


if __name__ == "__main__":
    if sys.argv[1:2] == ["watch"] and len(sys.argv) == 2:
        try:
            watch()
        except KeyboardInterrupt:
            pass
    elif sys.argv[1:2] == ["launch"] and _alert_id_argument():
        sys.exit(launch(_alert_id_argument()))
    elif sys.argv[1:2] == ["escalate"] and _alert_id_argument():
        escalate(_alert_id_argument())
    else:
        print("usage: loadalarm.py watch | loadalarm.py launch ALERT_ID | loadalarm.py escalate ALERT_ID", file=sys.stderr)
        sys.exit(2)
