"""The machine's memory and CPU load, shared by bin/load-check and hooks/memory-floor.py
(~/.claude/CLAUDE.md, "Check the load before heavy work").

The limits are plain data, and each stands for a property to be kept, not a proxy:

  memory available   4 GiB. MemAvailable is what the kernel could give a new allocation without
                     swapping hard, and it already excludes the RAM that compressed swap (zram)
                     occupies. Below it the kernel's out-of-memory killer is close: with the user's
                     anonymous memory pushed into swap and nothing left to reclaim, a session is aborted.
  memory pressure    20%, and only while memory available is under 8 GiB. /proc/pressure/memory
                     "some" avg10: the share of the last ten seconds in which some task was stalled
                     waiting for memory. systemd-oomd keys on the same measure at a higher level; this
                     is the earlier warning. The 8 GiB condition: the limit exists to stop an
                     out-of-memory kill, and pressure also passes it while a large model is being loaded
                     with plenty of memory free, a hold for a risk that is not there.
  cpu pressure       10%. /proc/pressure/cpu "some" avg60: the share of the last minute in which some
                     task was runnable and waiting for a CPU. This is the property the load limit
                     stood for (work queueing behind work); the load average counts runnable tasks
                     whether or not anything waited. The value 10 is a choice inside the useful range of
                     5 to 15, a choice and not a finding.
  load average       a backstop, 3 times the hardware threads, on the 5-minute average. CPU pressure
                     judges whether work is waiting, and this catches a machine so far past its threads
                     that a pressure reading alone should not be trusted (the 5-minute average, because
                     the 1-minute one jumps for a few seconds under any parallel build).

The numbers are first values; tune them from the data on your machine. GPU use is reported and never gated;
what matters is whether work fits in its free memory.

Gating and reporting are separate. `gate_state` reads only what the limits judge (MemAvailable,
memory pressure, CPU pressure, the load average, the thread count) and is all the hook reads, so that a GPU
resetting, a hung sysfs file or a garbled zram statistic can never switch the memory gate off;
`measure` adds the readings that are only reported. Only MemAvailable is required (no MemAvailable
means no usable /proc/meminfo, and the hook then lets the call run); every other reading may be
missing or malformed and then comes back as None. `breaches` judges each limit on its own and skips
one whose reading is None.

Linux only. On macOS `measure` returns None (the hook then lets everything through) and
`measure_darwin` gives load-check a report; it is untested, written without a Mac to run it on.
"""
import os
import subprocess
import sys
import time

GIB = 1024**3
LIMITS = {
    "mem_available_floor": 4 * GIB,
    "mem_pressure_some_avg10": 20.0,
    "mem_pressure_judged_below_available": 8 * GIB,
    "cpu_pressure_some_avg60": 10.0,
    "load5_backstop_per_thread": 3.0,
}


def read(path):
    """The file's text, or None if it cannot be read. Undecodable bytes (a process may name itself
    anything) become U+FFFD instead of raising."""
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def attempt(f, *args):
    """f(*args), or None if it raises: an optional reading must not take the gate down with it."""
    try:
        return f(*args)
    except Exception:
        return None


def meminfo(proc):
    """Bytes for each /proc/meminfo field the kernel gives in kB; the unit-less counts (HugePages_Total) are left out."""
    out = {}
    for line in (read(f"{proc}/meminfo") or "").splitlines():
        name, _, rest = line.partition(":")
        fields = rest.split()
        if len(fields) == 2 and fields[1] == "kB":
            try:
                out[name] = int(fields[0]) * 1024
            except ValueError:
                pass
    return out


def pressure(proc, resource="memory"):
    """{"some": {"avg10": %, "avg60": %, "avg300": %}, "full": {...}} from /proc/pressure/<resource>
    (PSI, pressure stall information: "some" is the share of time at least one task was stalled,
    "full" the share all runnable tasks were), or None where the kernel has no PSI. A line this does
    not understand is skipped."""
    out = {}
    for line in (read(f"{proc}/pressure/{resource}") or "").splitlines():
        words = line.split()
        try:
            values = dict(w.split("=") for w in words[1:])
            out[words[0]] = {w: float(values[w]) for w in ("avg10", "avg60", "avg300")}
        except (IndexError, KeyError, ValueError):
            continue
    return out or None


def loadavg(proc):
    """(load1, load5, load15) from /proc/loadavg, or three Nones."""
    try:
        one, five, fifteen = map(float, (read(f"{proc}/loadavg") or "").split()[:3])
        return one, five, fifteen
    except ValueError:
        return None, None, None


def cpu_threads(proc):
    """The number of online hardware threads, counted from /proc/stat, or None. Not os.cpu_count():
    that honours the PYTHON_CPU_COUNT variable, and the load average is the whole machine's."""
    n = sum(1 for line in (read(f"{proc}/stat") or "").splitlines()
            if line.startswith("cpu") and line[3:4].isdigit())
    return n or None


def zram_stats(sys_root):
    """{"stored": bytes of data held, "resident": bytes of RAM it occupies} summed over every zram
    device (mm_stat fields one and three), or None with no zram. stored / resident is the
    compression ratio."""
    stored = resident = 0
    found = False
    base = f"{sys_root}/block"
    for dev in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        fields = (read(f"{base}/{dev}/mm_stat") or "").split() if dev.startswith("zram") else []
        try:
            s, r = int(fields[0]), int(fields[2])
        except (IndexError, ValueError):
            continue
        stored += s
        resident += r
        found = True
    return {"stored": stored, "resident": resident} if found else None


def gpus(sys_root):
    """[{card, device, vram_used, vram_total, gtt_used, gtt_total}] for each amdgpu device,
    largest VRAM first: the first is taken to be the compute GPU.
    A device whose files cannot be read is left out."""
    out = []
    base = f"{sys_root}/class/drm"
    for card in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        dev = f"{base}/{card}/device"
        if not (card.startswith("card") and card[4:].isdigit() and os.path.exists(f"{dev}/mem_info_vram_used")):
            continue
        try:
            out.append({"card": card, "device": (read(f"{dev}/device") or "").strip(),
                        **{k: int(read(f"{dev}/mem_info_{k}")) for k in
                           ("vram_used", "vram_total", "gtt_used", "gtt_total")}})
        except (TypeError, ValueError):
            continue
    return sorted(out, key=lambda g: -g["vram_total"])


def gate_state(proc="/proc"):
    """The readings the limits judge, as a plain map (None for one that is missing), or None off Linux.
    Five small file reads. Raises only if /proc/meminfo has no MemAvailable. `breaches` needs nothing else."""
    if not sys.platform.startswith("linux"):
        return None
    mem = meminfo(proc)
    return {
        "mem_available": mem["MemAvailable"],
        "mem_pressure": pressure(proc),
        "cpu_pressure": attempt(pressure, proc, "cpu"),  # optional: a bad CPU reading must not switch the memory gate off
        "load5": loadavg(proc)[1],
        "threads": cpu_threads(proc),
    }


def measure(proc="/proc", sys_root="/sys"):
    """The whole state for a report: the gate readings plus everything that is only reported. None
    off Linux. Raises only if /proc/meminfo has no MemAvailable."""
    gate = gate_state(proc)
    if gate is None:
        return None
    mem = meminfo(proc)
    load1, load5, load15 = loadavg(proc)
    return {
        **gate,
        "mem_total": mem.get("MemTotal"),
        "swap_total": mem.get("SwapTotal", 0),
        "swap_free": mem.get("SwapFree", 0),
        "zram": attempt(zram_stats, sys_root),
        "load1": load1, "load15": load15,
        "gpus": attempt(gpus, sys_root) or [],
    }


def gib(n):
    return "unknown" if n is None else f"{n / GIB:.1f} GiB"


def breaches(state, limits=LIMITS):
    """One sentence for each limit the state is past; [] when none. A reading that is missing (no
    PSI, no load average, no thread count) is not judged."""
    out = []
    if state["mem_available"] < limits["mem_available_floor"]:
        # truncated, not rounded: a value under the floor must never print as the floor
        out.append(f"memory available is {int(state['mem_available'] / GIB * 100) / 100:.2f} GiB, below its "
                   f"{limits['mem_available_floor'] / GIB:.2f} GiB floor")
    p = ((state["mem_pressure"] or {}).get("some") or {}).get("avg10")
    if (p is not None and p >= limits["mem_pressure_some_avg10"]
            and state["mem_available"] < limits["mem_pressure_judged_below_available"]):
        out.append(f"memory pressure is {p:.0f}% (share of the last 10 s some task stalled on memory), "
                   f"at or above its {limits['mem_pressure_some_avg10']:.0f}% limit, with only "
                   f"{int(state['mem_available'] / GIB * 100) / 100:.2f} GiB available")
    c = ((state.get("cpu_pressure") or {}).get("some") or {}).get("avg60")
    if c is not None and c >= limits["cpu_pressure_some_avg60"]:
        out.append(f"CPU pressure is {c:.0f}% (share of the last 60 s some task waited for a CPU), "
                   f"at or above its {limits['cpu_pressure_some_avg60']:.0f}% limit")
    if state["threads"] and state["load5"] is not None:
        ceiling = limits["load5_backstop_per_thread"] * state["threads"]
        if state["load5"] >= ceiling:
            out.append(f"5-minute load average is {state['load5']:.1f}, at or above its backstop of {ceiling:.1f} "
                       f"({limits['load5_backstop_per_thread']} times {state['threads']} threads)")
    return out


def cpu_ticks(proc="/proc"):
    """{pid: (name, utime + stime in clock ticks)} for every process that can be read now."""
    out = {}
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        text = read(f"{proc}/{entry}/stat")
        if not text:
            continue
        # the name sits in parentheses and may itself hold spaces and parentheses: split after the last one
        head, _, rest = text.rpartition(")")
        fields = rest.split()
        try:
            ticks = int(fields[11]) + int(fields[12])  # utime, stime: fields 14 and 15 of the line
        except (IndexError, ValueError):
            continue
        name = "".join(c if c.isprintable() else "?" for c in head.partition("(")[2])
        out[entry] = (name, ticks)
    return out


def busiest_processes(n=5, interval=0.4, proc="/proc", sleep=time.sleep, hz=None):
    """[{"name", "cores", "procs"}] for the n programs using the most CPU over the next `interval`
    seconds: two readings of every process's CPU time, the difference divided by the time between
    them, so it is what the machine is doing now and not a process's average over its whole life.
    `cores` is how many hardware threads' worth of work the program is doing (the machine's thread count is the whole
    machine). Summed over processes of the same name, like top_processes. A process that started or
    ended between the readings is left out. This is the cause of a load-average breach, which
    top_processes (ranked by memory) does not show."""
    hz = hz or os.sysconf("SC_CLK_TCK")
    before = cpu_ticks(proc)
    start = time.monotonic()
    sleep(interval)
    after = cpu_ticks(proc)
    elapsed = max(time.monotonic() - start, 1e-6)
    by_name = {}
    for pid, (name, ticks) in after.items():
        if pid not in before or before[pid][0] != name:
            continue
        used = max(ticks - before[pid][1], 0) / hz / elapsed
        cores, count = by_name.get(name, (0.0, 0))
        by_name[name] = (cores + used, count + 1)
    ranked = sorted(by_name.items(), key=lambda kv: -kv[1][0])[:n]
    return [{"name": name, "cores": cores, "procs": count} for name, (cores, count) in ranked if cores > 0]


def top_processes(n=8, proc="/proc"):
    """[{"name", "resident", "swapped", "procs"}] for the n programs with the largest footprint,
    ranked by resident plus swapped bytes. Resident is anonymous plus shared memory (RssAnon +
    RssShmem); swapped is VmSwap, memory pushed out to swap, which is where a big user's memory goes
    under pressure. Summed over every process of the same name (the kernel's 15-character name, so
    every python3 script is one line), so a browser's thirty processes are one. File-backed pages
    are left out, so a model mapped from a file does not show here (the GPU's system-memory line
    does show part of it); memory shared between processes counts once for each."""
    by_name = {}
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        fields = {}
        for line in (read(f"{proc}/{entry}/status") or "").splitlines():
            key, _, rest = line.partition(":")
            if key in ("Name", "RssAnon", "RssShmem", "VmSwap"):
                fields[key] = rest.strip()
        if "RssAnon" not in fields:  # a kernel thread, or the process ended mid-read
            continue
        try:
            resident = sum(int(fields.get(k, "0 kB").split()[0]) for k in ("RssAnon", "RssShmem")) * 1024
            swapped = int(fields.get("VmSwap", "0 kB").split()[0]) * 1024
        except (IndexError, ValueError):
            continue
        # the name is whatever the process chose: printable characters only, so it cannot carry terminal escapes
        name = "".join(c if c.isprintable() else "?" for c in fields.get("Name", "?"))
        r, s, count = by_name.get(name, (0, 0, 0))
        by_name[name] = (r + resident, s + swapped, count + 1)
    ranked = sorted(by_name.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:n]
    return [{"name": name, "resident": r, "swapped": s, "procs": count} for name, (r, s, count) in ranked]


def measure_darwin():
    """Untested. A map for load-check on macOS: the free-memory percentage from memory_pressure, the
    swap line from sysctl, and the load average against the core count."""
    def run(*cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    free = [l for l in run("memory_pressure").splitlines() if "free percentage" in l]
    return {
        "mem_free_line": free[0].strip() if free else None,
        "swap_line": run("sysctl", "-n", "vm.swapusage").strip() or None,
        "load1": os.getloadavg()[0], "load5": os.getloadavg()[1], "load15": os.getloadavg()[2],
        "threads": os.cpu_count(),
    }
