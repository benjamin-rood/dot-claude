"""Tests for handoff-nudge.py. Run: python3 -B -I ~/.claude/hooks/test_handoff_nudge.py

The hook must compute 65% of the auto-compact window the session really has. The window comes from the
model's own modelSettings entry before the top-level autoCompactWindow, so a session on a model with a
1,000,000-token window must not be nudged at 65% of the 300,000-token top-level value. The end-to-end
tests run the hook as a separate `python3 -I` process against a fake transcript and settings.json,
because that is how settings.json registers it. Run with -B so a same-size edit cannot reuse stale
bytecode and hide a mutation from the tests.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "handoff-nudge.py")
spec = importlib.util.spec_from_file_location("handoff_nudge", HOOK)
nudge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nudge)

SONNET = "claude-sonnet-5-5"
SETTINGS = {
    "autoCompactWindow": 300000,
    "modelSettings": {
        "claude-sonnet-5-5": {"autoCompactWindow": 1000000},
        "claude-opus-5-5": {"autoCompactWindow": 500000},
        "claude-opus-5": {"effortLevel": "high"},
    },
}


class Config(tempfile.TemporaryDirectory):
    """A temporary CLAUDE_CONFIG_DIR holding the given settings.json (or none)."""

    def __init__(self, settings=None):
        super().__init__()
        if settings is not None:
            with open(os.path.join(self.name, "settings.json"), "w") as f:
                json.dump(settings, f)


class CanonicalTests(unittest.TestCase):
    def test_spellings_of_one_model_share_a_key(self):
        for spelling in (SONNET, SONNET + "[1m]", SONNET + "-20261001", SONNET + "@20261001",
                         "anthropic." + SONNET + "-20261001-v1:0",
                         "us.anthropic." + SONNET + "-20261001-v1:0"):
            self.assertEqual(nudge.canonical(spelling), SONNET, spelling)

    def test_neighbouring_models_stay_distinct(self):
        self.assertNotEqual(nudge.canonical("claude-sonnet-5"), nudge.canonical(SONNET))
        self.assertNotEqual(nudge.canonical("claude-opus-5"), nudge.canonical("claude-opus-5-5"))


class WindowTests(unittest.TestCase):
    def window(self, settings, model=SONNET, env=None):
        old = os.environ.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        if env is not None:
            os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = env
        saved = nudge.CONFIG
        try:
            with Config(settings) as cfg:
                nudge.CONFIG = cfg
                return nudge.window(model)
        finally:
            nudge.CONFIG = saved
            os.environ.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
            if old is not None:
                os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = old

    def test_model_entry_beats_top_level(self):
        self.assertEqual(self.window(SETTINGS), 1_000_000)
        self.assertEqual(self.window(SETTINGS, "claude-opus-5-5"), 500_000)

    def test_dated_and_1m_spellings_find_the_entry(self):
        self.assertEqual(self.window(SETTINGS, SONNET + "-20261001"), 1_000_000)
        self.assertEqual(self.window(SETTINGS, SONNET + "[1m]"), 1_000_000)

    def test_model_without_a_window_uses_the_top_level_value(self):
        self.assertEqual(self.window(SETTINGS, "claude-opus-5"), 300_000)
        self.assertEqual(self.window(SETTINGS, "claude-sonnet-5"), 300_000)
        self.assertEqual(self.window(SETTINGS, None), 300_000)

    def test_environment_variable_beats_everything(self):
        self.assertEqual(self.window(SETTINGS, env="150k"), 150_000)

    def test_no_settings_file_uses_the_default(self):
        self.assertEqual(self.window(None), nudge.DEFAULT_WINDOW)
        self.assertEqual(self.window({}), nudge.DEFAULT_WINDOW)

    def test_auto_means_unknown(self):
        per_model = {"modelSettings": {SONNET: {"autoCompactWindow": "auto"}}, "autoCompactWindow": 300000}
        self.assertIsNone(self.window(per_model))
        self.assertIsNone(self.window({"autoCompactWindow": "auto"}))
        self.assertIsNone(self.window(SETTINGS, env="auto"))

    def test_unusable_value_falls_through_to_the_next_source(self):
        bad = {"modelSettings": {SONNET: {"autoCompactWindow": "lots"}}, "autoCompactWindow": 300000}
        self.assertEqual(self.window(bad), 300_000)


class EndToEndTests(unittest.TestCase):
    def run_hook(self, settings, used, model=SONNET):
        """Run the hook as a subprocess; returns its stdout (empty when it stays silent)."""
        with Config(settings) as cfg:
            transcript = os.path.join(cfg, "t.jsonl")
            with open(transcript, "w") as f:
                f.write(json.dumps({"message": {"role": "assistant", "model": model,
                                                "usage": {"input_tokens": used}}}) + "\n")
            env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_AUTO_COMPACT_WINDOW"}
            env["CLAUDE_CONFIG_DIR"] = cfg
            payload = json.dumps({"session_id": "s1", "transcript_path": transcript})
            done = subprocess.run([sys.executable, "-I", HOOK], input=payload, text=True,
                                  capture_output=True, env=env, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout

    def test_one_million_window_is_not_nudged_at_the_top_level_figure(self):
        # 400,000 tokens is past 65% of 300,000 (195,000) but under 65% of 1,000,000 (650,000).
        self.assertEqual(self.run_hook(SETTINGS, 400_000), "")

    def test_one_million_window_is_nudged_past_650000(self):
        out = json.loads(self.run_hook(SETTINGS, 700_000))
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("1,000,000-token window", text)
        self.assertIn("70%", text)

    def test_model_without_an_entry_is_nudged_at_the_top_level_figure(self):
        out = json.loads(self.run_hook(SETTINGS, 200_000, model="claude-opus-5"))
        self.assertIn("300,000-token window", out["hookSpecificOutput"]["additionalContext"])

    def test_auto_window_stays_silent(self):
        auto = {"modelSettings": {SONNET: {"autoCompactWindow": "auto"}}, "autoCompactWindow": 300000}
        self.assertEqual(self.run_hook(auto, 900_000), "")


if __name__ == "__main__":
    unittest.main()
