#!/usr/bin/env python3
"""Tests for loadalarm-notify.py. Run: python3 -I ~/.claude/hooks/test_loadalarm_notify.py"""
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


notify = load("loadalarm_notify", "loadalarm-notify.py")
alarm = load("loadalarm", "loadalarm.py")

ALERT = {"t": 1000000.25, "kind": "alert", "id": 1000000247, "over": ["CPU pressure is 11%"], "tool": "Bash",
         "session": "deadbeef-0000", "cwd": "/home/user/x"}


class NotificationText(unittest.TestCase):
    def test_alert_is_critical_and_says_the_limit(self):
        urgency, title, body = notify.notification(ALERT)
        self.assertEqual(urgency, "critical")
        self.assertIn("CPU pressure is 11%", body)
        self.assertIn("deadbeef", body)
        self.assertIn("1000000247", body)

    def test_launched_ok_is_normal(self):
        got = notify.notification({"kind": "launched", "alert": 5, "exit": 0, "session": "feedface"})
        self.assertEqual(got[0], "normal")
        self.assertIn("feedface", got[2])

    def test_launch_failure_is_critical(self):
        got = notify.notification({"kind": "launched", "alert": 5, "exit": 1, "session": None, "output": "boom"})
        self.assertEqual(got[0], "critical")
        self.assertIn("boom", got[2])

    def test_acknowledged_while_waiting_is_not_a_failure(self):
        self.assertIsNone(notify.notification({"kind": "launched", "alert": 5, "exit": None, "session": None}))

    def test_other_facts_are_not_shown(self):
        for kind in ("launch", "launching"):
            self.assertIsNone(notify.notification({"kind": kind, "alert": 5}))

    def test_markup_and_control_characters_and_length_are_neutralised(self):
        got = notify.notification(dict(ALERT, cwd="<b>x</b>&\n\x1b[31m" + "y" * 1000))
        body = got[2]
        self.assertNotIn("<b>", body)
        self.assertNotIn("\n", body)
        self.assertNotIn("\x1b", body)
        self.assertLess(len(body), 800)


class Following(unittest.TestCase):
    def test_only_facts_appended_after_start_are_delivered(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "signals.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps(dict(ALERT, id=1)) + "\n")  # old: must not be replayed
            got, done = [], threading.Event()
            t = threading.Thread(target=lambda: notify.main(d, deliver=lambda *a: got.append(a), poll=0.05,
                                                            stop=done.is_set))
            t.start()
            time.sleep(0.3)
            with open(path, "a") as f:
                f.write("not json\n[1]\n")
                f.write(json.dumps(dict(ALERT, id=2)) + "\n")
                f.write(json.dumps({"kind": "launch", "alert": 2}) + "\n")
                f.write(json.dumps({"kind": "launched", "alert": 2, "exit": 0, "session": "abcd1234"}))
                f.write("\n")
            time.sleep(0.5)
            done.set()
            t.join(5)
            self.assertEqual([g[1] for g in got], ["Load guard alert", "Load guard: investigation started"])
            self.assertIn("Alert 2 ", got[0][2])

    def test_a_partial_line_waits_for_its_newline(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "signals.jsonl")
            got, done = [], threading.Event()
            t = threading.Thread(target=lambda: notify.main(d, deliver=lambda *a: got.append(a), poll=0.05,
                                                            stop=done.is_set))
            t.start()
            time.sleep(0.3)
            line = json.dumps(ALERT)
            with open(path, "a") as f:
                f.write(line[:20])
                f.flush()
                time.sleep(0.3)
                self.assertEqual(got, [])
                f.write(line[20:] + "\n")
            time.sleep(0.5)
            done.set()
            t.join(5)
            self.assertEqual(len(got), 1)


class NotTheCoordinatorsWatcher(unittest.TestCase):
    def test_guard_does_not_take_this_process_for_the_watcher(self):
        """The property: a running notifier must not make the guard think the coordinator is reading alerts."""
        with tempfile.TemporaryDirectory() as proc:
            os.makedirs(os.path.join(proc, "4242"))
            argv = ["/usr/bin/python3", "-I", "/home/user/.claude/hooks/loadalarm-notify.py"]
            with open(os.path.join(proc, "4242", "cmdline"), "wb") as f:
                f.write(b"\0".join(a.encode() for a in argv) + b"\0")
            self.assertEqual(alarm.watcher_pids(proc=proc, me=1), [])
            os.makedirs(os.path.join(proc, "4243"))
            argv = ["python3", "-I", "/home/user/.claude/hooks/loadalarm.py", "watch"]
            with open(os.path.join(proc, "4243", "cmdline"), "wb") as f:
                f.write(b"\0".join(a.encode() for a in argv) + b"\0")
            self.assertEqual(alarm.watcher_pids(proc=proc, me=1), [4243])  # the check can fail: the real watcher counts


if __name__ == "__main__":
    unittest.main()
