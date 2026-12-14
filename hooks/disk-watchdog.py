#!/usr/bin/env python3
"""The disk floors, for processes Claude Code sessions started (~/.claude/CLAUDE.md, "Never fill the disk").

Runs as the user service disk-watchdog.service. Every TICK seconds it measures the room on each
filesystem in diskspace.FLOORS (20 GiB on /, 2 GiB of the user's quota on /tmp). Below a floor, it
pauses (SIGSTOP) every process that a Claude Code session started and that is adding to that
filesystem, and raises a critical desktop notification. Once every filesystem is back at its resume
level, it resumes (SIGCONT) what it paused. The gap between floor and resume level exists so that a
resumed writer does not take the room straight back under the floor and flap every tick.

"Started by a Claude Code session" is CLAUDECODE=1 in the process's environment: Claude Code sets it
for everything its tools run, and children inherit it, including work detached under systemd. The
Claude Code processes the operator talks to do not carry it, so sessions stay responsive; their own
tool calls are held by ~/.claude/hooks/disk-floor.py. A Claude Code process that a tool started (a
headless `claude -p` worker) does carry it, and is paused like any other writer a session started.

Exempt: a process whose tool call began while some filesystem was below its floor. The hook then
turns every such call into a permission prompt, so it runs on the operator's yes, and is often the
du or rm that frees the room. "Its tool call" is its oldest ancestor carrying CLAUDECODE=1, provided
that ancestor's parent is a Claude Code process (`is_claude`): that is the shell a tool call ran.
"Began while below" means that ancestor's start time falls in one of the spans, kept from tick to
tick, during which this watchdog found a floor crossed; a span stays recorded until no live process
began before its end, so a brief rise above the floor does not re-judge an approved call. A loop
started before the crossing stays judged through every child it spawns, since the loop is the
ancestor. A process whose parent exited, reparented to init or a subreaper, has lost its tool call
and is never exempt, so a detached writer spawned after the crossing by an older process is judged.
The exemption rests on the hook having prompted. It does not hold where the hook let the call run
unprompted: when it could not measure or failed (it fails open by design), for a tool outside its
list, or in a session whose permission mode skips its prompt.

"Adding to" depends on what the kernel counts, which depends on the filesystem's type:
  - A disk-backed filesystem (for example btrfs): write_bytes in /proc/<pid>/io rose since the previous
    tick, or, for a process first seen this tick, since it started (the count is cumulative). It
    counts storage writes, and a parent adds in the counts of the children it reaps, so a loop that
    keeps spawning short-lived writers is caught through the loop itself.
  - A memory-backed one (for example a tmpfs): its pages never reach storage, so write_bytes stays 0
    (a 200 MB write to /tmp leaves write_bytes at 0). Nor does "wrote something and holds
    a file there" work: Claude Code sends every command's output to a file under /tmp, so every
    process a session starts holds one open for writing. The test is the one that matters: a file
    on that filesystem, held open for writing by the process, grew since the previous tick, whichever
    process was holding it then. A file no process was seen holding then grew if it was modified
    since that tick and is not empty. A writer that lives less than a millisecond or two escapes that
    test: a loop of short dd runs, each writing a new 5 MB file to /tmp, goes uncaught for many ticks
    below the floor. So when the room on a memory-backed filesystem was
    already below its floor at the previous tick and has fallen since, some writer the test cannot
    see is at work (or something outside the sessions is writing, and the sessions' writers yield
    to it), and every process whose wchar rose is paused too. wchar counts every write, a parent's
    including the children it reaps, so the loop is caught through itself; a process writing only to
    a pipe is paused with it, in that state only. A disk-backed filesystem needs no such step:
    write_bytes already attributes every writer a session started.
At the service's first tick there are no previous readings, and nothing is judged.

Not seen: space taken without writing data, such as fallocate, reflinks, or writes through a
memory map; and a writer faster than a floor per tick (diskspace.py). Seen too broadly: write_bytes
does not say which device took the writes, so while / is below its floor a session's writer to
another disk is paused too, until / is back at its resume level.

A filesystem that cannot be measured keeps its last reading, so a failed measurement neither
resumes nor pauses anything; one never measured counts as having room, as in the hook.

What it paused is a set of (pid, start time) values kept in $XDG_RUNTIME_DIR/disk-watchdog.json,
written before the processes are stopped, so a restart of this service resumes them. Stopping the
service leaves them paused and says so; it resumes them when it next runs and room is back. A
process stopped by anyone else (the operator's kill -STOP, a job-control stop) is never resumed by
it, nor is one of its own that someone else resumed and stopped again. A pid whose start time no
longer matches is a different process and is dropped.

Why: a full disk stops every session at once, and a rule in prose did not keep space free; a mechanism does.
"""
import json
import os
import signal
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from diskspace import FLOORS, gib, room  # noqa: E402

TICK = 1  # seconds; a scan of every session-started process took 9 ms
MEMORY_BACKED = {"tmpfs", "ramfs"}
PAUSED_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
                           "disk-watchdog.json")


def fstype(path):
    """The type of the filesystem mounted at path, from the mount table."""
    found = None  # the last mount at path is the one in effect
    with open("/proc/self/mountinfo") as f:
        for line in f:
            fields = line.split()
            if fields[4] == path:
                found = fields[fields.index("-") + 1]
    return found


def clock():
    """Now, in the units of a process's start time in /proc/<pid>/stat: clock ticks since boot."""
    with open("/proc/uptime") as f:
        return float(f.read().split()[0]) * os.sysconf("SC_CLK_TCK")


def held_files(pid):
    """{(device, inode): (blocks, mtime)} for the files pid holds open for writing."""
    files = {}
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return files  # gone since its other readings
    for fd in fds:
        try:
            with open(f"/proc/{pid}/fdinfo/{fd}") as f:
                info = dict(line.split(":", 1) for line in f if ":" in line)
            flags = int(info["flags"], 8)
            if flags & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR):
                st = os.stat(f"/proc/{pid}/fd/{fd}")
                files[st.st_dev, st.st_ino] = (st.st_blocks, st.st_mtime)
        except (OSError, KeyError, ValueError):
            continue
    return files


def claude_processes():
    """{pid: {state, ppid, start, write_bytes, wchar, files, command}} for every live process
    carrying CLAUDECODE=1."""
    found = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                if b"CLAUDECODE=1" not in f.read().split(b"\0"):
                    continue
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read().rsplit(")", 1)[1].split()  # fields 3 onward
            with open(f"/proc/{pid}/io") as f:
                io = dict(line.split(": ") for line in f.read().splitlines())
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                command = f.read().replace(b"\0", b" ").decode(errors="replace").strip()[:160]
        except OSError:
            continue  # gone, or not ours
        if stat[0] == "Z":
            continue
        found[pid] = {"state": stat[0], "ppid": int(stat[1]), "start": int(stat[19]),
                      "write_bytes": int(io["write_bytes"]), "wchar": int(io["wchar"]),
                      "files": held_files(pid), "command": command}
    return found


def is_claude(pid):
    """Whether pid is a Claude Code process, the parent of every tool call's shell."""
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip() == "claude"
    except OSError:
        return False


def call_start(pid, procs):
    """The start time of the tool call pid belongs to, or None if it belongs to none: that of its
    oldest ancestor in procs, if that ancestor's parent is a Claude Code process."""
    seen = set()
    while procs[pid]["ppid"] in procs and pid not in seen:
        seen.add(pid)
        pid = procs[pid]["ppid"]
    return procs[pid]["start"] if is_claude(procs[pid]["ppid"]) else None


def approved(start, spans):
    """Whether a tool call that began at start began while a floor was crossed, so the hook prompted."""
    return start is not None and any(a <= start and (b is None or start <= b) for a, b in spans)


def adds_to(floor, now, before, sizes, since, unexplained):
    """Whether a process is adding to floor's filesystem. now: its readings this tick; before: its
    readings at the previous tick, empty if it was not seen then; sizes: {(device, inode): blocks}
    of every file held open for writing at the previous tick, which was at wall-clock time since;
    unexplained: the room kept falling below the floor since the previous tick."""
    if not floor["memory"]:
        return now["write_bytes"] > before.get("write_bytes", 0)
    if unexplained and now["wchar"] > before.get("wchar", 0):
        return True
    def grew(key, blocks, mtime):
        if key in sizes:
            return blocks > sizes[key]
        return mtime >= since and blocks > 0
    return any(grew(key, blocks, mtime)
               for key, (blocks, mtime) in now["files"].items() if key[0] == floor["dev"])


def load_paused():
    """{pid: start time} of the processes this service paused and has not yet resumed."""
    try:
        with open(PAUSED_FILE) as f:
            return {int(pid): start for pid, start in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def save_paused(paused):
    """Record paused; a failure goes to the journal, since holding the floor matters more."""
    tmp = PAUSED_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({str(pid): start for pid, start in paused.items()}, f)
        os.replace(tmp, PAUSED_FILE)
    except OSError as e:
        print(f"cannot record the paused processes in {PAUSED_FILE}: {e}", flush=True)


def notify(summary, body):
    print(f"{summary}: {body}", flush=True)  # the journal keeps the record
    try:  # not waited on, so a hanging notification cannot delay the next pause
        subprocess.Popen(["notify-send", "-u", "critical", "-a", "disk-watchdog", summary, body],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def measure(floors):
    """{path: room} for each filesystem that can be measured; a failure goes to the journal."""
    rooms = {}
    for f in floors:
        try:
            rooms[f["path"]] = room(f["path"])
        except Exception as e:
            print(f"cannot measure {f['path']}: {e}", flush=True)
    return rooms


def tick(floors, state):
    """One tick: measure, pause, resume. state carries the previous tick's readings and is updated."""
    now = clock()
    wall = time.time()
    procs = claude_processes()
    rooms = {**state["rooms"], **measure(floors)}  # one that cannot be measured keeps its last reading
    paused = state["paused"]
    changed = False
    for pid in [pid for pid, start in paused.items()
                if procs.get(pid, {}).get("start") != start or procs[pid]["state"] != "T"]:
        del paused[pid]  # gone, the pid now names another process, or someone else resumed it
        changed = True
    spans = state["spans"]  # [start, end or None]: clock spans during which a floor was crossed
    if any(rooms.get(f["path"], f["floor"]) < f["floor"] for f in floors):
        if not spans or spans[-1][1] is not None:
            spans.append([now, None])
    elif spans and spans[-1][1] is None:
        spans[-1][1] = now
    oldest = min((p["start"] for p in procs.values()), default=now)
    spans[:] = [s for s in spans if s[1] is None or s[1] >= oldest]  # no live call began in the rest
    for f in floors:
        path = f["path"]
        if rooms.get(path, f["floor"]) >= f["floor"]:
            continue
        if state["since"] is None:
            continue  # no previous readings to judge against
        was = state["rooms"].get(path)
        unexplained = f["memory"] and was is not None and was < f["floor"] and rooms[path] < was
        targets = [pid for pid, p in procs.items()
                   if p["state"] != "T" and not approved(call_start(pid, procs), spans)
                   and adds_to(f, p, state["seen"].get(pid, {}), state["sizes"], state["since"],
                               unexplained)]
        if targets:
            paused.update((pid, procs[pid]["start"]) for pid in targets)
            save_paused(paused)  # on record before anything is stopped
        stopped = []
        for pid in targets:
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError:
                continue  # gone; dropped from paused next tick
            procs[pid]["state"] = "T"
            stopped.append(f"{pid} {procs[pid]['command']}")
        if stopped or path not in state["noticed"]:
            notify(f"Disk floor: {path} has {gib(rooms[path])} of room",
                   f"Below its {gib(f['floor'])} floor"
                   + (", and still falling: pausing every writer" if unexplained else "")
                   + f". Paused writers started by Claude Code until {gib(f['resume'])} is free:\n"
                   + ("\n".join(stopped) or "(none writing)"))
            state["noticed"].add(path)
    if all(rooms.get(f["path"], f["resume"]) >= f["resume"] for f in floors):
        if paused or state["noticed"]:
            resumed = []
            for pid in list(paused):
                try:
                    os.kill(pid, signal.SIGCONT)
                    resumed.append(f"{pid} {procs[pid]['command']}")
                except OSError:
                    pass
            paused.clear()
            changed = True
            notify("Disk floor: room is back on " + ", ".join(sorted(state["noticed"]) or ["every filesystem"]),
                   "Resumed:\n" + ("\n".join(resumed) or "(none were paused)"))
            state["noticed"] = set()
    if changed:
        save_paused(paused)
    state.update(seen=procs, rooms=rooms, since=wall,
                 sizes={key: blocks for p in procs.values() for key, (blocks, _) in p["files"].items()})


def main():
    if os.environ.get("CLAUDECODE") == "1":
        sys.exit("disk-watchdog must not run under Claude Code: it would pause itself")
    floors = [dict(f, memory=fstype(f["path"]) in MEMORY_BACKED, dev=os.stat(f["path"]).st_dev)
              for f in FLOORS]
    state = {"paused": load_paused(), "spans": [], "noticed": set(), "seen": {}, "rooms": {},
             "sizes": {}, "since": None}

    def stop(signum, frame):
        if state["paused"]:
            pids = " ".join(map(str, state["paused"]))
            notify("Disk floor: watchdog stopped",
                   f"Still paused: {pids}. Resumed once the service runs again and room is back, "
                   f"or by hand with kill -CONT {pids}")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    while True:
        try:
            tick(floors, state)
        except Exception:
            traceback.print_exc()  # one bad tick costs that tick, not the state
            sys.stdout.flush()
        time.sleep(TICK)


if __name__ == "__main__":
    main()
