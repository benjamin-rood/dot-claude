"""Tests for loadstate.py, bin/load-check and memory-floor.py. Run: python3 -B -I ~/.claude/hooks/test_loadstate.py

The gate must be able to fail: the hook tests drive memory-floor with a measured state past a limit
and check that it prompts (in-process, and as a separate `python3 -I` process with a limit forced),
and with a clean state that it lets the call through. Run with -B: a same-size edit made within the
same second can otherwise reuse stale bytecode, which hides a mutation from the tests.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import loadalarm  # noqa: E402
import loadstate  # noqa: E402

spec = importlib.util.spec_from_file_location("memory_floor", os.path.join(HERE, "memory-floor.py"))
memory_floor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(memory_floor)

LOAD_CHECK_PATH = os.path.join(HERE, "..", "bin", "load-check")
_loader = importlib.machinery.SourceFileLoader("load_check", LOAD_CHECK_PATH)
load_check = importlib.util.module_from_spec(importlib.util.spec_from_loader("load_check", _loader))
_loader.exec_module(load_check)

GIB = loadstate.GIB
HOME = os.path.expanduser("~")


def psi(some10, full10=0.0, some60=0.0):
    return {"some": {"avg10": some10, "avg60": some60, "avg300": 0.0}, "full": {"avg10": full10, "avg60": 0.0, "avg300": 0.0}}


def state(**over):
    base = {"mem_total": 30 * GIB, "mem_available": 20 * GIB, "swap_total": 60 * GIB, "swap_free": 60 * GIB,
            "mem_pressure": psi(0.0), "cpu_pressure": psi(0.0), "zram": None,
            "load1": 1.0, "load5": 1.0, "load15": 1.0, "threads": 16, "gpus": []}
    return {**base, **over}


def write(root, rel, text, mode="w"):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(text)


def seeded_home(d, name="home"):
    """A home whose load-guard state says an alert and an investigation were just made, so that a call the hook holds
    in it records a hold and starts nothing. Every test that runs the hook uses one: without it a held call would
    write the real operator's state and could start a real `claude --bg` session."""
    home = os.path.join(d, name)
    now = time.time()
    facts = [{"t": now, "kind": "alert", "id": 1, "over": ["test"], "tool": "Bash", "session": "t", "cwd": "/"},
             {"t": now, "kind": "launch", "alert": 1, "why": "test"}]
    write(home, ".local/state/loadguard/signals.jsonl", "".join(json.dumps(f) + "\n" for f in facts))
    return home


def good_tree(d):
    proc, sys_root = f"{d}/proc", f"{d}/sys"
    write(proc, "meminfo", "MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 400 kB\nSwapFree: 300 kB\nHugePages_Total: 7\nHugePageSize: 5 pages\n")
    write(proc, "loadavg", "1.50 2.50 3.50 1/200 999\n")
    write(proc, "stat", "cpu  1 2 3\ncpu0 1 2 3\ncpu1 1 2 3\ncpu2 1 2 3\nintr 5\n")
    write(proc, "pressure/memory", "some avg10=12.50 avg60=1.00 avg300=0.00 total=5\nfull avg10=3.00 avg60=0 avg300=0 total=1\n")
    write(proc, "pressure/cpu", "some avg10=40.00 avg60=1.00 avg300=0.00 total=5\n")
    write(sys_root, "block/zram0/mm_stat", "4096 64 20480 0 20480 0 0 0 0\n")
    write(sys_root, "block/zram1/mm_stat", "1000 10 500 0 500 0 0 0 0\n")
    write(sys_root, "block/nvme0n1/mm_stat", "9 9 9 0 0 0 0 0 0\n")  # not zram: not counted
    for card, device, vram in (("card1", "0x1001", 536870912), ("card2", "0x2002", 25769803776)):  # the larger is the later name
        dev = f"class/drm/{card}/device"
        write(sys_root, f"{dev}/device", device + "\n")
        write(sys_root, f"{dev}/mem_info_vram_used", "100\n")
        write(sys_root, f"{dev}/mem_info_vram_total", f"{vram}\n")
        write(sys_root, f"{dev}/mem_info_gtt_used", "7\n")
        write(sys_root, f"{dev}/mem_info_gtt_total", "9\n")
    write(sys_root, "class/drm/card1-DP-1/status", "connected\n")  # a connector, not a card
    for k in ("vram_used", "vram_total", "gtt_used", "gtt_total"):  # its device link leads to the card's files
        write(sys_root, f"class/drm/card1-DP-1/device/mem_info_{k}", "1\n")
    for node in ("renderD128",):  # a render node of the same device also has the memory files: not a card
        write(sys_root, f"class/drm/{node}/device/mem_info_vram_used", "1\n")
        write(sys_root, f"class/drm/{node}/device/mem_info_vram_total", "1\n")
    return proc, sys_root


class Measure(unittest.TestCase):
    def test_reads_a_proc_and_sys_tree(self):
        with tempfile.TemporaryDirectory() as d:
            proc, sys_root = good_tree(d)
            s = loadstate.measure(proc, sys_root)
            meminfo = loadstate.meminfo(proc)
        self.assertEqual((s["mem_total"], s["mem_available"]), (1000 * 1024, 250 * 1024))
        self.assertEqual((s["swap_total"], s["swap_free"]), (400 * 1024, 300 * 1024))
        self.assertIn("MemTotal", meminfo)
        self.assertNotIn("HugePages_Total", meminfo)  # a count with no unit
        self.assertNotIn("HugePageSize", meminfo)     # two fields, but not kB
        self.assertEqual(s["mem_pressure"]["some"], {"avg10": 12.5, "avg60": 1.0, "avg300": 0.0})
        self.assertEqual(s["mem_pressure"]["full"]["avg10"], 3.0)
        self.assertEqual(s["cpu_pressure"]["some"]["avg10"], 40.0)
        self.assertNotIn("full", s["cpu_pressure"])
        self.assertEqual((s["load1"], s["load5"], s["load15"]), (1.5, 2.5, 3.5))
        self.assertEqual(s["threads"], 3)  # cpu0..cpu2, not the aggregate "cpu" line
        self.assertEqual(s["zram"], {"stored": 5096, "resident": 20980})  # summed over zram0 and zram1 only
        self.assertEqual([g["card"] for g in s["gpus"]], ["card2", "card1"])  # largest VRAM first; no render node
        self.assertEqual((s["gpus"][0]["vram_used"], s["gpus"][0]["vram_total"]), (100, 25769803776))
        self.assertEqual((s["gpus"][0]["gtt_used"], s["gpus"][0]["gtt_total"]), (7, 9))
        self.assertEqual(s["gpus"][0]["device"], "0x2002")
        self.assertEqual(s["gpus"][1]["device"], "0x1001")

    def test_missing_optional_readings_are_none_not_errors(self):
        with tempfile.TemporaryDirectory() as d:
            write(f"{d}/proc", "meminfo", "MemTotal: 1 kB\nMemAvailable: 1 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
            s = loadstate.measure(f"{d}/proc", f"{d}/sys")
        self.assertIsNone(s["mem_pressure"])
        self.assertIsNone(s["cpu_pressure"])
        self.assertIsNone(s["zram"])
        self.assertEqual((s["load1"], s["load5"], s["load15"], s["threads"]), (None, None, None, None))
        self.assertEqual(s["gpus"], [])

    def test_no_memavailable_is_the_one_thing_that_raises(self):
        with tempfile.TemporaryDirectory() as d:
            write(f"{d}/proc", "meminfo", "MemTotal: 1 kB\n")
            with self.assertRaises(KeyError):
                loadstate.measure(f"{d}/proc", f"{d}/sys")

    def test_a_broken_optional_source_never_takes_the_gate_down(self):
        """Each breakage below once raised out of measure(), which the hook turns into 'let the call run'."""
        gpu = "class/drm/card1/device/"
        breakages = {
            "gpu file missing": lambda p, s: os.remove(f"{s}/{gpu}mem_info_gtt_total"),
            "gpu file empty": lambda p, s: write(s, gpu + "mem_info_gtt_total", ""),
            "gpu file a directory": lambda p, s: (os.remove(f"{s}/{gpu}mem_info_gtt_total"),
                                                  os.mkdir(f"{s}/{gpu}mem_info_gtt_total")),
            "gpu file garbage": lambda p, s: write(s, gpu + "mem_info_vram_total", "x\n"),
            "zram garbage": lambda p, s: write(s, "block/zram0/mm_stat", "a b c\n"),
            "zram short": lambda p, s: write(s, "block/zram0/mm_stat", "1 2\n"),
            "cpu pressure blank line": lambda p, s: write(p, "pressure/cpu", "\nsome avg10=1.0 avg60=0 avg300=0 total=1\n"),
            "cpu pressure missing avg300": lambda p, s: write(p, "pressure/cpu", "some avg10=1.0 avg60=0 total=1\n"),
            "cpu pressure garbage": lambda p, s: write(p, "pressure/cpu", "some avg10=zzz avg60=0 avg300=0\n"),
            "memory pressure blank": lambda p, s: write(p, "pressure/memory", "\n"),
            "memory pressure garbage": lambda p, s: write(p, "pressure/memory", "some avg10\nfoo=bar\n"),
            "loadavg one field": lambda p, s: write(p, "loadavg", "1.0\n"),
            "loadavg garbage": lambda p, s: write(p, "loadavg", "a b c\n"),
            "stat missing": lambda p, s: os.remove(f"{p}/stat"),
            "meminfo garbage line": lambda p, s: write(p, "meminfo", "MemTotal: 1000 kB\nMemAvailable: 250 kB\nBogus: x kB\n"),
        }
        for name, break_it in breakages.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                proc, sys_root = good_tree(d)
                break_it(proc, sys_root)
                s = loadstate.measure(proc, sys_root)
                loadstate.breaches(s)  # must not raise either
                self.assertEqual(s["mem_available"], 250 * 1024)

    def test_a_broken_gpu_is_left_out_and_the_other_still_reported(self):
        for name, break_it in {
            "file missing": lambda f: os.remove(f),
            "file empty": lambda f: write(os.path.dirname(f), os.path.basename(f), ""),
            "file garbage": lambda f: write(os.path.dirname(f), os.path.basename(f), "x\n"),
        }.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                proc, sys_root = good_tree(d)
                break_it(f"{sys_root}/class/drm/card2/device/mem_info_gtt_total")
                self.assertEqual([g["card"] for g in loadstate.measure(proc, sys_root)["gpus"]], ["card1"])

    def test_an_unexpected_error_in_an_optional_reader_is_contained(self):
        for name in ("zram_stats", "gpus"):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                proc, sys_root = good_tree(d)
                real = getattr(loadstate, name)
                setattr(loadstate, name, lambda *a: 1 / 0)
                try:
                    s = loadstate.measure(proc, sys_root)
                finally:
                    setattr(loadstate, name, real)
                self.assertEqual(s["mem_available"], 250 * 1024)
        with tempfile.TemporaryDirectory() as d:  # cpu pressure shares its reader with memory pressure
            proc, sys_root = good_tree(d)
            real = loadstate.pressure
            loadstate.pressure = lambda p, r="memory": real(p, r) if r == "memory" else 1 / 0
            try:
                s = loadstate.measure(proc, sys_root)
            finally:
                loadstate.pressure = real
            self.assertIsNone(s["cpu_pressure"])
            self.assertEqual(s["mem_pressure"]["some"]["avg10"], 12.5)

    def test_a_memory_breach_survives_every_optional_source_being_broken(self):
        with tempfile.TemporaryDirectory() as d:
            proc, sys_root = good_tree(d)  # 250 kB available: far below the floor
            write(proc, "loadavg", "garbage\n")
            write(proc, "pressure/memory", "garbage\n")
            os.remove(f"{proc}/stat")
            write(sys_root, "class/drm/card1/device/mem_info_gtt_total", "")
            (sentence,) = loadstate.breaches(loadstate.measure(proc, sys_root))
        self.assertIn("memory available", sentence)

    def test_a_missing_memtotal_does_not_disable_the_gate(self):
        with tempfile.TemporaryDirectory() as d:
            proc, sys_root = good_tree(d)
            write(proc, "meminfo", "MemAvailable: 250 kB\n")
            s = loadstate.measure(proc, sys_root)
            self.assertIsNone(s["mem_total"])
            self.assertEqual(len(loadstate.breaches(s)), 1)
            self.assertEqual(len(loadstate.breaches(loadstate.gate_state(proc))), 1)

    def test_the_gate_reads_only_the_five_files_it_judges(self):
        seen = []
        real = loadstate.read
        loadstate.read = lambda path: (seen.append(path), real(path))[1]
        try:
            with tempfile.TemporaryDirectory() as d:
                proc, sys_root = good_tree(d)
                loadstate.gate_state(proc)
                names = sorted(os.path.relpath(p, proc) for p in seen)
        finally:
            loadstate.read = real
        self.assertEqual(names, ["loadavg", "meminfo", "pressure/cpu", "pressure/memory", "stat"])

    def test_the_limits_are_in_binary_units(self):
        self.assertEqual(loadstate.LIMITS["mem_available_floor"], 4 * 1024**3)
        with tempfile.TemporaryDirectory() as d:
            for kb, breached in ((4 * 1024 * 1024, False), (4 * 1024 * 1024 - 1, True)):
                write(f"{d}/proc", "meminfo", f"MemTotal: 99999999 kB\nMemAvailable: {kb} kB\n")
                self.assertEqual(bool(loadstate.breaches(loadstate.gate_state(f"{d}/proc"))), breached, kb)

    def test_measure_is_none_off_linux(self):
        real, sys.platform = sys.platform, "darwin"
        try:
            self.assertIsNone(loadstate.measure())
            self.assertIsNone(loadstate.gate_state())
        finally:
            sys.platform = real

    def test_the_thread_count_ignores_the_python_cpu_count_variable(self):
        with tempfile.TemporaryDirectory() as d:
            proc, sys_root = good_tree(d)
            os.environ["PYTHON_CPU_COUNT"] = "1"
            try:
                self.assertEqual(loadstate.measure(proc, sys_root)["threads"], 3)
            finally:
                del os.environ["PYTHON_CPU_COUNT"]

    def test_a_process_name_that_is_not_utf8_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "5/status", b"Name:\tbad\xff\xfename\nRssAnon:\t10 kB\n", "wb")
            self.assertEqual(loadstate.top_processes(8, d)[0]["procs"], 1)


class Breaches(unittest.TestCase):
    def test_a_clean_state_passes(self):
        self.assertEqual(loadstate.breaches(state()), [])

    def test_each_limit_alone(self):
        self.assertEqual(len(loadstate.breaches(state(mem_available=3 * GIB))), 1)
        self.assertEqual(len(loadstate.breaches(state(mem_available=6 * GIB, mem_pressure=psi(25.0)))), 1)
        self.assertEqual(len(loadstate.breaches(state(cpu_pressure=psi(0.0, some60=15.0)))), 1)
        self.assertEqual(len(loadstate.breaches(state(load5=50.0))), 1)

    def test_the_limits_themselves(self):
        self.assertEqual(loadstate.breaches(state(mem_available=4 * GIB)), [])       # floor is "below"
        self.assertEqual(len(loadstate.breaches(state(mem_available=6 * GIB, mem_pressure=psi(20.0)))), 1)  # limit is "at or above"
        self.assertEqual(loadstate.breaches(state(mem_available=6 * GIB, mem_pressure=psi(19.9))), [])
        self.assertEqual(len(loadstate.breaches(state(cpu_pressure=psi(0.0, some60=10.0)))), 1)   # at or above
        self.assertEqual(loadstate.breaches(state(cpu_pressure=psi(0.0, some60=9.9))), [])
        self.assertEqual(len(loadstate.breaches(state(load5=48.0))), 1)
        self.assertEqual(loadstate.breaches(state(load5=47.9)), [])

    def test_the_load_ceiling_scales_with_the_threads(self):
        self.assertEqual(len(loadstate.breaches(state(threads=4, load5=12.0))), 1)
        self.assertEqual(loadstate.breaches(state(threads=4, load5=11.9)), [])

    def test_a_reading_just_under_the_floor_does_not_print_as_the_floor(self):
        (sentence,) = loadstate.breaches(state(mem_available=4 * GIB - 1024**2))
        self.assertIn("3.99 GiB", sentence)

    def test_memory_pressure_is_judged_only_while_memory_available_is_low(self):
        # pressure can pass 20% during a model load with 22 GiB available
        self.assertEqual(loadstate.breaches(state(mem_available=22 * GIB, mem_pressure=psi(21.0))), [])
        self.assertEqual(loadstate.breaches(state(mem_available=8 * GIB, mem_pressure=psi(30.0))), [])   # "under" 8 GiB
        (sentence,) = loadstate.breaches(state(mem_available=8 * GIB - 1024**2, mem_pressure=psi(30.0)))
        self.assertIn("with only", sentence)
        self.assertIn("GiB available", sentence)

    def test_cpu_pressure_is_judged_over_the_last_minute_not_the_last_ten_seconds(self):
        self.assertEqual(loadstate.breaches(state(cpu_pressure=psi(80.0, some60=9.0))), [])   # a short spike
        (sentence,) = loadstate.breaches(state(cpu_pressure=psi(0.0, some60=12.0)))
        self.assertIn("CPU pressure is 12%", sentence)

    def test_a_missing_cpu_pressure_is_not_judged(self):
        self.assertEqual(loadstate.breaches(state(cpu_pressure=None)), [])
        s = state(); del s["cpu_pressure"]
        self.assertEqual(loadstate.breaches(s), [])

    def test_the_load_average_is_only_a_backstop(self):
        # a burst of 5-minute load 27 to 40 with memory fine must not hold (an earlier limit of 24 did)
        self.assertEqual(loadstate.breaches(state(load5=40.0)), [])
        (sentence,) = loadstate.breaches(state(load5=60.0))
        self.assertIn("backstop of 48.0", sentence)

    def test_transient_one_minute_load_is_not_judged(self):
        self.assertEqual(loadstate.breaches(state(load1=60.0)), [])

    def test_full_stall_alone_is_not_the_gate(self):
        self.assertEqual(loadstate.breaches(state(mem_pressure=psi(0.0, full10=90.0))), [])

    def test_a_missing_reading_is_not_judged_and_does_not_hide_the_others(self):
        self.assertEqual(loadstate.breaches(state(mem_pressure=None)), [])
        self.assertEqual(loadstate.breaches(state(load5=None)), [])
        self.assertEqual(loadstate.breaches(state(threads=None, load5=99.0)), [])
        self.assertEqual(len(loadstate.breaches(state(threads=None, load5=None, mem_available=GIB))), 1)

    def test_several_at_once(self):
        self.assertEqual(len(loadstate.breaches(state(mem_available=GIB, load5=50.0, mem_pressure=psi(30.0)))), 3)

    def test_every_limit_is_reported_independently_of_the_others(self):
        # the CPU sentence must not be hidden by, or hide, another breach (a mutant that suppressed it survived the first suite)
        every = state(mem_available=GIB, mem_pressure=psi(30.0), cpu_pressure=psi(0.0, some60=15.0), load5=60.0)
        sentences = loadstate.breaches(every)
        self.assertEqual(len(sentences), 4)
        self.assertEqual([("memory available" in x, "memory pressure" in x, "CPU pressure" in x, "5-minute load" in x) for x in sentences],
                         [(True, False, False, False), (False, True, False, False), (False, False, True, False), (False, False, False, True)])
        self.assertEqual(len(loadstate.breaches(state(cpu_pressure=psi(0.0, some60=15.0), load5=60.0))), 2)
        self.assertEqual(len(loadstate.breaches(state(mem_available=GIB, cpu_pressure=psi(0.0, some60=15.0)))), 2)


class TopProcesses(unittest.TestCase):
    def status(self, root, pid, name, anon=None, shmem=None, swap=None):
        lines = [f"Name:\t{name}"] + ([f"RssAnon:\t{anon} kB"] if anon is not None else []) \
            + ([f"RssShmem:\t{shmem} kB"] if shmem is not None else []) \
            + ([f"VmSwap:\t{swap} kB"] if swap is not None else [])
        write(root, f"{pid}/status", "\n".join(lines) + "\n")

    def test_sums_by_program_name_and_ranks_by_resident_plus_swapped(self):
        with tempfile.TemporaryDirectory() as d:
            self.status(d, 10, "brave", anon=1000, shmem=100, swap=0)
            self.status(d, 11, "brave", anon=2000, shmem=0, swap=50)
            self.status(d, 12, "ollama", anon=100, shmem=0, swap=9000)  # mostly in swap: still the largest
            self.status(d, 13, "kthreadd")  # a kernel thread has no RssAnon
            write(d, "14/cmdline", "")      # a process with no readable status
            write(d, "meminfo", "x")        # not a process
            top = loadstate.top_processes(8, d)
        self.assertEqual(top, [{"name": "ollama", "resident": 100 * 1024, "swapped": 9000 * 1024, "procs": 1},
                               {"name": "brave", "resident": 3100 * 1024, "swapped": 50 * 1024, "procs": 2}])

    def test_names_with_spaces_and_colons(self):
        with tempfile.TemporaryDirectory() as d:
            self.status(d, 1, "Web Content: x", anon=5, shmem=0)
            self.assertEqual(loadstate.top_processes(8, d)[0]["name"], "Web Content: x")

    def test_a_status_with_garbage_numbers_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "1/status", "Name:\tx\nRssAnon:\tabc kB\n")
            write(d, "2/status", "Name:\ty\nRssAnon:\n")
            self.status(d, 3, "ok", anon=1, shmem=0)
            self.assertEqual([p["name"] for p in loadstate.top_processes(8, d)], ["ok"])

    def test_a_name_cannot_carry_terminal_escapes_and_may_be_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.status(d, 1, "evil\x1b[2Jname", anon=5, shmem=0)
            write(d, "2/status", "RssAnon:\t3 kB\n")
            names = sorted(p["name"] for p in loadstate.top_processes(8, d))
        self.assertEqual(names, ["?", "evil?[2Jname"])

    def test_n_limits_the_list(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, name in enumerate("abc", start=1):
                self.status(d, pid, name, anon=pid, shmem=0)
            self.assertEqual([p["name"] for p in loadstate.top_processes(2, d)], ["c", "b"])


class BusiestProcesses(unittest.TestCase):
    """busiest_processes reads each process's CPU time twice and ranks by the difference: the cause of a
    load-average breach, which the memory ranking of top_processes does not show."""

    def stat(self, root, pid, name, utime, stime):
        # the real layout: pid (name) state then 11 fields before utime, which is field 14 of the line
        write(root, f"{pid}/stat", f"{pid} ({name}) S " + " ".join(["0"] * 10) + f" {utime} {stime} 0 0\n")

    def run_with(self, before, after, interval=1.0, hz=100):
        with tempfile.TemporaryDirectory() as d:
            for pid, name, u, s in before:
                self.stat(d, pid, name, u, s)

            def sleep(_):  # the second reading: what the processes have used by the end of the interval
                for pid, name, u, s in after:
                    self.stat(d, pid, name, u, s)
                time.sleep(0.05)
            return loadstate.busiest_processes(5, interval, d, sleep, hz)

    def test_ranks_by_cpu_used_between_the_readings_and_sums_by_name(self):
        got = self.run_with(
            before=[(1, "python3", 1000, 0), (2, "python3", 500, 0), (3, "ffmpeg", 10, 0), (4, "idle", 99999, 0)],
            after=[(1, "python3", 1100, 20), (2, "python3", 600, 0), (3, "ffmpeg", 410, 0), (4, "idle", 99999, 0)])
        self.assertEqual([p["name"] for p in got], ["ffmpeg", "python3"])  # idle used nothing: left out
        self.assertEqual([p["procs"] for p in got], [1, 2])
        self.assertGreater(got[0]["cores"], got[1]["cores"] * 0.9)
        self.assertGreater(got[0]["cores"], 0)

    def test_a_name_with_spaces_and_parentheses_and_a_process_that_started_in_between(self):
        got = self.run_with(
            before=[(1, "Web Content (x)", 0, 0)],
            after=[(1, "Web Content (x)", 100, 0), (2, "newcomer", 5000, 0)])
        self.assertEqual([p["name"] for p in got], ["Web Content (x)"])  # newcomer has no first reading

    def test_unreadable_entries_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "5/stat", "garbage")
            write(d, "meminfo", "x")
            self.assertEqual(loadstate.busiest_processes(5, 0.0, d, lambda _: None, 100), [])


class LoadCheck(unittest.TestCase):
    def run_main(self, argv, st, top=()):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = load_check.main(argv, measure=lambda: st, top_processes=lambda: list(top))
        return code, out.getvalue(), err.getvalue()

    def test_exit_status_is_1_exactly_when_a_limit_is_passed(self):
        for argv in ([], ["--brief"], ["--json"]):
            self.assertEqual(self.run_main(argv, state())[0], 0, argv)
            self.assertEqual(self.run_main(argv, state(mem_available=GIB))[0], 1, argv)

    def test_the_verdict_names_the_breach(self):
        _, out, _ = self.run_main([], state(mem_available=GIB))
        self.assertTrue(out.startswith("BELOW A LIMIT: memory available is 1.00 GiB"), out)
        _, out, _ = self.run_main(["--brief"], state(mem_available=GIB))
        self.assertTrue(out.startswith("OVER | memory available is 1.00 GiB"), out)

    def test_brief_is_one_line_with_the_numbers(self):
        _, out, _ = self.run_main(["--brief"], state(swap_free=50 * GIB, mem_available=19 * GIB, cpu_pressure=psi(2.0, some60=7.0)))
        self.assertIn("cpu-pressure 7.0% (60 s)", out)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("avail 19.0 GiB of 30.0 GiB", out)
        self.assertIn("swap 10.0 GiB", out)
        self.assertIn("load5 1.0 on 16 threads", out)

    def test_json_is_a_map_with_the_breaches(self):
        _, out, _ = self.run_main(["--json"], state(load5=50.0), top=[{"name": "x", "resident": 1, "swapped": 2, "procs": 1}])
        got = json.loads(out)
        self.assertEqual(len(got["breaches"]), 1)
        self.assertEqual(got["top_processes"][0]["name"], "x")
        self.assertEqual(got["threads"], 16)

    def test_the_report_carries_the_numbers(self):
        st = state(swap_free=50 * GIB, zram={"stored": 12 * GIB, "resident": 4 * GIB}, cpu_pressure=psi(2.0, some60=7.0),
                   gpus=[{"card": "card1", "device": "0x2002", "vram_used": 6 * GIB, "vram_total": 24 * GIB,
                          "gtt_used": GIB, "gtt_total": 15 * GIB},
                         {"card": "card2", "device": "0x1001", "vram_used": GIB // 2, "vram_total": GIB // 2,
                          "gtt_used": 0, "gtt_total": 15 * GIB}])
        _, out, _ = self.run_main([], st, top=[{"name": "brave", "resident": 4 * GIB, "swapped": 2 * GIB, "procs": 35}])
        self.assertIn("swap 10.0 GiB used of 60.0 GiB", out)
        self.assertIn("CPU pressure 7.0% over 60 s (limit 10%)", out)          # the 60 s window, not the 10 s one (2.0)
        self.assertIn("while under 8.0 GiB available", out)
        self.assertIn("holds 12.0 GiB in 4.0 GiB of RAM (compression 3.0:1)", out)
        self.assertIn("VRAM 6.0 GiB used of 24.0 GiB, 18.0 GiB free", out)
        self.assertEqual(out.count("compute GPU"), 1)
        self.assertIn("brave", out)
        self.assertIn("35 processes", out)
        self.assertIn("4.0 GiB resident", out)
        self.assertIn("2.0 GiB swapped", out)
        self.assertIn("(backstop 48.0)", out)
        self.assertIn("floor 4.0 GiB", out)

    def test_the_compression_ratio_needs_a_gigabyte_stored_and_some_ram_held(self):
        for zram, shows in (({"stored": 4096, "resident": 20480}, False),   # fixed overhead only
                            ({"stored": 2 * GIB, "resident": 0}, False),    # zero-filled pages: no divide by zero
                            ({"stored": 2 * GIB, "resident": GIB}, True)):
            code, out, err = self.run_main([], state(zram=zram))
            self.assertEqual((code, err), (0, ""), zram)
            self.assertEqual("compression" in out, shows, zram)

    def test_the_ratio_shows_at_exactly_a_gigabyte_stored(self):
        _, out, _ = self.run_main([], state(zram={"stored": GIB, "resident": GIB // 2}))
        self.assertIn("compression 2.0:1", out)

    def test_an_unknown_total_is_reported_as_unknown(self):
        code, out, err = self.run_main([], state(mem_total=None))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("unknown total", out.replace("memory: unknown total", "unknown total"))
        code, out, _ = self.run_main(["--brief"], state(mem_total=None))
        self.assertIn("of unknown", out)

    def test_help_is_an_unknown_argument(self):
        self.assertEqual(self.run_main(["--help"], state())[0], 2)

    def test_no_gpu_and_no_zram_lines(self):
        _, out, _ = self.run_main([], state(gpus=[], zram=None))
        self.assertNotIn("gpu ", out)
        self.assertIn("compressed swap (zram): none", out)

    def test_a_single_gpu_is_not_called_the_compute_gpu(self):
        _, out, _ = self.run_main([], state(gpus=[{"card": "card2", "device": "0x1", "vram_used": 0, "vram_total": GIB,
                                                   "gtt_used": 0, "gtt_total": GIB}]))
        self.assertNotIn("compute GPU", out)

    def test_an_unavailable_reading_is_not_reported_as_passed(self):
        _, out, _ = self.run_main([], state(mem_pressure=None, load5=None))
        self.assertNotIn("None", out)
        self.assertIn("memory pressure unavailable", out)
        self.assertIn("not judged", out)
        _, out, _ = self.run_main(["--brief"], state(mem_pressure=None, threads=None, load5=None))
        self.assertNotIn("None", out)

    def test_unknown_flags_and_internal_errors_are_status_2_not_1(self):
        code, _, err = self.run_main(["--bref"], state())
        self.assertEqual(code, 2)
        self.assertIn("unknown argument", err)

        def boom():
            raise RuntimeError("x")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = load_check.main([], measure=boom)
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("RuntimeError", err.getvalue())

    def test_the_real_machine_runs_clean_in_every_mode(self):
        for flag in ([], ["--brief"], ["--json"]):
            r = subprocess.run([sys.executable, "-I", LOAD_CHECK_PATH, *flag], capture_output=True, text=True, cwd="/")
            self.assertIn(r.returncode, (0, 1), (flag, r.stderr))
            self.assertEqual(r.stderr, "")
            over = bool(json.loads(r.stdout)["breaches"]) if flag == ["--json"] else \
                r.stdout.startswith(("BELOW A LIMIT", "OVER |"))
            self.assertEqual(r.returncode == 1, over, flag)


class Decision(unittest.TestCase):
    OVER = ["memory available is 1.00 GiB, below its 4.00 GiB floor"]

    def held(self, cmd, tool="Bash"):
        return memory_floor.decision(tool, cmd, self.OVER) is not None

    def test_work_starting_tools_are_held(self):
        for tool in ("Bash", "Monitor", "Agent", "Task", "Workflow"):
            out = memory_floor.decision(tool, "ls", self.OVER)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask", tool)
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreToolUse", tool)
            self.assertIn("1.00 GiB", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_every_breach_is_in_the_reason(self):
        over = ["memory available is 1.00 GiB, below its 4.00 GiB floor", "5-minute load average is 30.0, at or above 24.0"]
        reason = memory_floor.decision("Bash", "ls", over)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("1.00 GiB", reason)
        self.assertIn("30.0", reason)

    def test_the_reason_says_why_who_and_when_it_is_safe_to_approve(self):
        busiest = [{"name": "bash", "cores": 12.3, "procs": 40}]
        memory = [{"name": "ollama", "resident": 5 * 1024**3, "swapped": 0, "procs": 1}]
        reason = memory_floor.decision("Bash", "ls", self.OVER, busiest, memory)["hookSpecificOutput"][
            "permissionDecisionReason"]
        self.assertIn("a hold, not an error", reason)
        self.assertIn("bash (12.3 of the threads, 40 processes)", reason)
        self.assertIn("ollama (5.0 GiB, 1 process)", reason)
        self.assertIn("load-check --brief", reason)
        self.assertIn("stale", reason)

    def test_the_hold_does_not_depend_on_the_causes_being_known(self):
        out = memory_floor.decision("Bash", "ls", self.OVER, None, None)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_reading_writing_and_reaching_the_operator_are_not(self):
        for tool in ("Read", "Grep", "Write", "Edit", "AskUserQuestion", "SendMessage"):
            self.assertIsNone(memory_floor.decision(tool, None, self.OVER), tool)

    def test_nothing_over_nothing_held(self):
        self.assertIsNone(memory_floor.decision("Bash", "make -j16", []))

    def test_load_check_alone_is_exempt(self):
        for cmd in ("~/.claude/bin/load-check", "~/.claude/bin/load-check --json", "~/.claude/bin/load-check --brief",
                    "~/.claude/bin/load-check --brief --json", "$HOME/.claude/bin/load-check", f"{HOME}/.claude/bin/load-check",
                    "  ~/.claude/bin/load-check  ", "\t~/.claude/bin/load-check\t", "~/.claude/bin/load-check\n"):
            self.assertFalse(self.held(cmd), repr(cmd))

    def test_nothing_else_is_exempt(self):
        for cmd in ("~/.claude/bin/load-check; make -j16", "~/.claude/bin/load-check && make", "~/.claude/bin/load-check | tee x",
                    "~/.claude/bin/load-check $(make)", "~/.claude/bin/load-check\nmake", "~/.claude/bin/load-check > f",
                    "x ~/.claude/bin/load-check", "~/.claude/bin/load-check-other", "~/.claude/bin/load-check --json=x",
                    "~/.claude/bin/load-check -j", "~/.claude/bin/load-check --help", "~/.claude/bin/load-check --other",
                    "~/.claude/bin/load-check\n--help", "~/.claude/bin/load-check --json\n--x", "\n\n~/.claude/bin/load-check",
                    "~/.claude/bin/load-check\n\n", "~/.claude/bin/load-check --brief --json\r",
                    "~/.claude/bin/load-check　--json", "~/.claude/bin/load-check --json",
                    "~/.claude/bin/load-check --brief\n; make", "~/.claude/bin/load-check --x",
                    "~/.claude/bin/load-check --brief--json", "~/.claude/bin/load-check --brief,--json",
                    "~/Xclaude/bin/load-check", "~/.claude/bin/load-checkX", "~/.claude/bin/load-check---brief",
                    "load-check", "python3 ~/.claude/bin/load-check", "~/.claude/bin/load-check 2>&1",
                    "~/.claude/bin/load-check | head", '"$HOME"/.claude/bin/load-check',
                    "/home/;make;/.claude/bin/load-check", "/home/$(make)/.claude/bin/load-check",
                    "/home/`make`/.claude/bin/load-check", "/home/other/.claude/bin/load-check",
                    "/tmp/.claude/bin/load-check", f"{HOME}x/.claude/bin/load-check", f"{HOME}/../x/.claude/bin/load-check",
                    "~root/.claude/bin/load-check", "$HOMEX/.claude/bin/load-check", "", "   "):
            self.assertTrue(self.held(cmd), repr(cmd))

    def test_a_home_that_the_shell_would_split_is_never_written_out(self):
        for home in ("/home/a b", "/home/a;touch pwn;", "/home/$(x)", "/home/a*b", "/home/a\\b", "/home/a'b", ""):
            pattern = memory_floor.load_check_pattern(home)
            self.assertIsNotNone(pattern.match("~/.claude/bin/load-check --brief"), home)  # ~ is always safe
            for form in (f"{home}/.claude/bin/load-check", "$HOME/.claude/bin/load-check"):
                self.assertIsNone(pattern.match(form), (home, form))

    def test_a_plain_home_is_matched_literally_with_its_dots_escaped(self):
        pattern = memory_floor.load_check_pattern("/home/a.b")
        self.assertIsNotNone(pattern.match("/home/a.b/.claude/bin/load-check"))
        self.assertIsNotNone(pattern.match("$HOME/.claude/bin/load-check"))
        self.assertIsNone(pattern.match("/home/aXb/.claude/bin/load-check"))

    def test_the_exemption_is_for_bash_only_and_for_strings_only(self):
        self.assertTrue(self.held("~/.claude/bin/load-check", "Agent"))
        self.assertTrue(self.held(["~/.claude/bin/load-check"]))
        self.assertTrue(self.held(None))


class Hook(unittest.TestCase):
    """The hook in this process. loadalarm.on_hold is replaced for every call: the real one writes the operator's
    load-guard state and can start a `claude --bg` session. self.alarms records what the hook handed to it."""

    def run_hook(self, event, measured, on_hold=None):
        real, real_alarm = loadstate.gate_state, loadalarm.on_hold
        self.alarms = []
        loadstate.gate_state = measured
        loadalarm.on_hold = on_hold or (lambda ev, over: self.alarms.append((ev, over)))
        out, err = io.StringIO(), io.StringIO()
        try:
            sys.stdin = io.StringIO(json.dumps(event))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = memory_floor.main()
        finally:
            loadstate.gate_state, loadalarm.on_hold = real, real_alarm
            sys.stdin = sys.__stdin__
        return code, out.getvalue(), err.getvalue()

    def test_a_held_call_is_handed_to_the_alarm_with_the_limits_passed(self):
        event = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "make -j16"}}
        _, out, _ = self.run_hook(event, lambda: state(mem_available=GIB))
        self.assertEqual(len(self.alarms), 1)
        self.assertEqual(self.alarms[0][0], event)
        self.assertEqual(len(self.alarms[0][1]), 1)
        self.assertIn("memory available", self.alarms[0][1][0])

    def test_a_call_that_runs_is_not_handed_to_the_alarm(self):
        self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}}, lambda: state())
        self.run_hook({"tool_name": "Bash", "tool_input": {"command": "~/.claude/bin/load-check"}},
                      lambda: state(mem_available=GIB))
        self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, lambda: state(mem_available=GIB))
        self.assertEqual(self.alarms, [])

    def test_an_alarm_that_fails_changes_neither_the_prompt_nor_the_exit_code(self):
        def broken(ev, over):
            raise OSError("disk full")
        code, out, err = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                       lambda: state(mem_available=GIB), broken)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("alarm", err)

    def test_prompts_for_a_command_when_memory_is_short(self):
        code, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make -j16"}},
                                     lambda: state(mem_available=GIB))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_prompts_for_a_subagent_when_load_is_high(self):
        _, out, _ = self.run_hook({"tool_name": "Agent", "tool_input": {"prompt": "x"}}, lambda: state(load5=50.0))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_every_breach_reaches_the_prompt(self):
        _, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                  lambda: state(mem_available=GIB, load5=50.0))
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("memory available", reason)
        self.assertIn("5-minute load", reason)

    def test_a_missing_or_malformed_tool_input_is_held_not_waved_through(self):
        for event in ({"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": "make"},
                      {"tool_name": "Bash", "tool_input": ["make"]}, {"tool_name": "Bash", "tool_input": {"command": 7}}):
            _, out, _ = self.run_hook(event, lambda: state(mem_available=GIB))
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask", event)

    def test_the_hook_reads_only_the_gate(self):
        real, loadstate.measure = loadstate.measure, lambda *a: 1 / 0
        try:
            _, out, err = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                        lambda: state(mem_available=GIB))
        finally:
            loadstate.measure = real
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_lets_a_command_through_when_clean(self):
        _, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}}, lambda: state())
        self.assertEqual(out, "")

    def test_lets_load_check_through_when_short(self):
        _, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "~/.claude/bin/load-check"}},
                                  lambda: state(mem_available=GIB))
        self.assertEqual(out, "")

    def test_a_breach_still_prompts_when_threads_and_load_cannot_be_read(self):
        _, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                  lambda: state(mem_available=GIB, threads=None, load5=None, gpus=[]))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_fails_open_when_it_cannot_measure(self):
        def boom():
            raise OSError("no /proc")
        code, out, err = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}}, boom)
        self.assertEqual((code, out), (0, ""))
        self.assertIn("memory-floor", err)

    def test_fails_open_off_linux(self):
        _, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}}, lambda: None)
        self.assertEqual(out, "")

    def test_fails_open_on_unreadable_input(self):
        for text in ("not json", "", "null", "[]", '"x"', '{"tool_name": ["Bash"]}'):
            sys.stdin = io.StringIO(text)
            try:
                with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(memory_floor.main(), 0, text)
                self.assertEqual(out.getvalue(), "", text)
            finally:
                sys.stdin = sys.__stdin__

    def run_with_causes(self, event, measured, busiest, top, on_hold=None):
        """run_hook with loadstate's two cause readers replaced, so a test sets what they return (or that they raise)
        and counts how often main() asked. Returns (code, out, err, calls)."""
        calls = []
        real = loadstate.busiest_processes, loadstate.top_processes

        def fake(name, answer):
            def reader(*a, **k):
                calls.append(name)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return reader
        loadstate.busiest_processes, loadstate.top_processes = fake("busiest", busiest), fake("top", top)
        try:
            code, out, err = self.run_hook(event, measured, on_hold)
        finally:
            loadstate.busiest_processes, loadstate.top_processes = real
        return code, out, err, calls

    def test_the_prompt_names_the_programs_the_hook_measured(self):
        busiest = [{"name": "cc1plus", "cores": 9.5, "procs": 2}]
        top = [{"name": "ollama", "resident": 5 * 1024**3, "swapped": 0, "procs": 1}]
        _, out, _, calls = self.run_with_causes({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                                lambda: state(mem_available=GIB), busiest, top)
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("cc1plus (9.5 of the threads, 2 processes)", reason)
        self.assertIn("ollama (5.0 GiB, 1 process)", reason)
        self.assertEqual(sorted(calls), ["busiest", "top"])

    def test_a_failing_cause_reader_still_holds_the_call_and_still_alarms(self):
        for broken in ((OSError("no /proc"), []), ([], OSError("no /proc"))):
            code, out, err, _ = self.run_with_causes({"tool_name": "Bash", "tool_input": {"command": "make"}},
                                                     lambda: state(mem_available=GIB), *broken)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask", broken)
            self.assertIn("causes", err)
            self.assertEqual(len(self.alarms), 1, broken)

    def test_the_causes_are_measured_only_for_a_call_that_is_held(self):
        passing = (({"tool_name": "Bash", "tool_input": {"command": "make"}}, lambda: state()),
                   ({"tool_name": "Bash", "tool_input": {"command": "~/.claude/bin/load-check --brief"}},
                    lambda: state(mem_available=GIB)),
                   ({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, lambda: state(mem_available=GIB)))
        for event, measured in passing:
            _, out, _, calls = self.run_with_causes(event, measured, [], [])
            self.assertEqual((out, calls), ("", []), event)

    def test_a_tool_that_starts_no_work_does_not_even_measure_the_machine(self):
        asked = []
        for tool in ("Read", "Edit", "SendMessage", "AskUserQuestion"):
            code, out, _ = self.run_hook({"tool_name": tool, "tool_input": {}},
                                         lambda: asked.append(tool) or state(mem_available=GIB))
            self.assertEqual((code, out), (0, ""), tool)
        self.assertEqual(asked, [])

    def test_the_decision_is_printed_before_the_alarm_runs(self):
        seen = []
        self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}}, lambda: state(mem_available=GIB),
                      lambda ev, over: seen.append(sys.stdout.getvalue()))
        self.assertEqual(len(seen), 1)
        self.assertEqual(json.loads(seen[0])["hookSpecificOutput"]["permissionDecision"], "ask")


class HookAsAProcess(unittest.TestCase):
    """The hook exactly as settings.json runs it: a separate `python3 -I` process fed an event on stdin."""
    HOOK = os.path.join(HERE, "memory-floor.py")

    def run_hook(self, event, script=None, home=None):
        with tempfile.TemporaryDirectory() as d:
            return subprocess.run([sys.executable, "-I", script or self.HOOK], input=json.dumps(event),
                                  capture_output=True, text=True, cwd="/", env={"HOME": home or seeded_home(d)})

    def test_imports_and_runs_on_the_real_machine(self):
        r = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make"}})
        self.assertEqual((r.returncode, r.stderr), (0, ""))  # a failed import would leave its message on stderr
        if r.stdout:  # the real machine is past a limit right now: then it must be a well-formed prompt
            self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["hookEventName"], "PreToolUse")

    def test_a_home_with_a_space_still_runs_and_exempts_only_the_tilde_form(self):
        with tempfile.TemporaryDirectory() as d:
            home = seeded_home(d, "h dir")
            write(d, "driver.py", f"import sys, runpy\nsys.path.insert(0, {HERE!r})\nimport loadstate\n"
                                  f"loadstate.LIMITS['mem_available_floor'] = 1024**4\n"
                                  f"runpy.run_path({self.HOOK!r}, run_name='__main__')\n")
            driver = os.path.join(d, "driver.py")
            def go(cmd):
                return subprocess.run([sys.executable, "-I", driver], capture_output=True, text=True, cwd="/", env={"HOME": home},
                                      input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}))
            tilde = go("~/.claude/bin/load-check --brief")
            written = go(f"{home}/.claude/bin/load-check --brief")
            dollar = go("$HOME/.claude/bin/load-check --brief")
        self.assertEqual((tilde.returncode, tilde.stdout), (0, ""))
        for r in (written, dollar):
            self.assertEqual(r.returncode, 0)
            self.assertIn('"ask"', r.stdout)

    def test_prompts_when_a_limit_is_forced(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "driver.py", f"import sys, runpy\nsys.path.insert(0, {HERE!r})\nimport loadstate\n"
                                  f"loadstate.LIMITS['mem_available_floor'] = 1024**4\n"
                                  f"runpy.run_path({self.HOOK!r}, run_name='__main__')\n")
            driver = os.path.join(d, "driver.py")
            home = seeded_home(d)
            held = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "make -j16"}}, driver, home)
            passed = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "~/.claude/bin/load-check --brief"}}, driver, home)
            read = self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, driver, home)
        self.assertEqual((held.returncode, held.stderr), (0, ""))
        out = json.loads(held.stdout)["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "ask"))
        self.assertEqual((passed.stdout, read.stdout), ("", ""))


if __name__ == "__main__":
    unittest.main()
