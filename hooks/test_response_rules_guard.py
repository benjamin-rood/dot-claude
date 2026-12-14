"""Tests of the response-rules guard: hooks/response-rules-guard.sh with hooks/responseturn.py.

    python3 -I -m unittest discover -s hooks -p 'test_response_rules_guard.py'
    RR_LIVE=1 python3 -I -m unittest discover -s hooks -p 'test_response_rules_guard.py'

The first runs the guard with a stand-in `claude` that records what it was asked and answers as told: what is
judged, how often a turn can be refused, and failing open. The second also asks the real model.
"""
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

HOOKS = pathlib.Path(__file__).resolve().parent
GUARD = HOOKS / "response-rules-guard.sh"
TURN = HOOKS / "responseturn.py"
RULES = HOOKS.parent / "rules" / "response-rules.md"
STRUCTURED = "report-in-full-structured"
STYLE = HOOKS.parent / "output-styles" / f"{STRUCTURED}.md"

FAKE = """#!/usr/bin/env python3
import json, os, sys
open(os.environ["FAKE_ASKED"], "a").write(sys.stdin.read() + "\\n<<<END>>>\\n")
verdict = os.environ["FAKE_VERDICT"]
if verdict == "NOISY":
    print("Warning: ignoring extra certs", file=sys.stderr)
    verdict = "FAIL"
if verdict == "BROKEN":
    sys.exit("no network")
items = [{"token": "Zeta lane", "why": "not said"}] if verdict == "FAIL" else []
buried = [{"action": "tell me when it is healthy", "where": "last item of a findings list"}] if verdict == "BURIED" else []
print(json.dumps({"type": "result", "structured_output": {
    "verdict": "FAIL" if verdict == "BURIED" else verdict, "unexpanded": items, "buried": buried, "detail": ""}}))
"""


def typed(text, **extra):
    return {"type": "user", "uuid": str(uuid.uuid4()), "message": {"content": text}, **extra}


def said(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def styled(name):
    """Claude Code's record of the output style a session runs under."""
    return {"type": "attachment", "attachment": {"type": "output_style", "style": name}}


def instructed(name):
    """Its record of the style's instructions; None is a switch to the default style, which writes no other."""
    style = None if name is None else {"name": name, "prompt": "..."}
    return {"type": "attachment", "attachment": {"type": "output_style_instructions", "style": style}}


def question(text, header="Choice", options=(("Yes", "go on"), ("No", "stop"))):
    return {"header": header, "question": text, "multiSelect": False,
            "options": [{"label": label, "description": description} for label, description in options]}


def asked(call, *questions):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call, "name": "AskUserQuestion", "input": {"questions": list(questions)}}]}}


def result(call, content, is_error=None):
    block = {"type": "tool_result", "tool_use_id": call, "content": content}
    if is_error is not None:
        block["is_error"] = is_error
    return {"type": "user", "uuid": str(uuid.uuid4()), "message": {"content": [block]}}


def feedback(text):
    return typed("Stop hook feedback:\n[guard]: " + text, isMeta=True)


class Guard(unittest.TestCase):
    live = False
    style = None  # the output style the transcript records; None records nothing

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.session = "test-" + str(uuid.uuid4())
        self.transcript = self.dir / "transcript.jsonl"
        self.asked = self.dir / "asked.txt"
        self.env = dict(os.environ)
        self.env.pop("RR_GUARD_CHILD", None)
        if not self.live:
            self.env.pop("CLAUDE_CONFIG_DIR", None)  # the guard must read the fake home's files
            (self.dir / "bin").mkdir()
            (self.dir / "bin" / "claude").write_text(FAKE)
            (self.dir / "bin" / "claude").chmod(0o755)
            (self.dir / ".claude" / "rules").mkdir(parents=True)
            shutil.copy(RULES, self.dir / ".claude" / "rules")
            (self.dir / ".claude" / "output-styles").mkdir()
            shutil.copy(STYLE, self.dir / ".claude" / "output-styles")
            self.env.update(HOME=str(self.dir), PATH=f"{self.dir / 'bin'}:{self.env['PATH']}",
                            FAKE_ASKED=str(self.asked), FAKE_VERDICT="PASS")

    def without_claude(self):
        """A PATH holding every system program but claude, wherever this machine installs it."""
        tools = self.dir / "tools"
        tools.mkdir()
        for folder in ("/usr/bin", "/bin"):
            for program in pathlib.Path(folder).iterdir():
                link = tools / program.name
                if program.name != "claude" and not link.is_symlink():
                    link.symlink_to(program)
        (self.dir / "bin" / "claude").unlink()
        self.env["PATH"] = str(tools)

    def record(self, *entries):
        if self.style:
            entries = (instructed(self.style), styled(self.style), *entries)
        chained, previous = [], None
        for entry in entries:  # each entry names the one before it, as Claude Code's do, unless it says otherwise
            entry = {"uuid": str(uuid.uuid4()), "parentUuid": previous, **entry}
            previous = entry["uuid"]
            chained.append(entry)
        self.transcript.write_text("".join(json.dumps(e) + "\n" for e in chained))

    def show(self, delta, message="m", index=0, final=True, **extra):
        """Run the MessageDisplay hook on one batch of lines."""
        payload = {"session_id": self.session, "hook_event_name": "MessageDisplay", "message_id": message,
                   "index": index, "final": final, "delta": delta, **extra}
        subprocess.run(["python3", "-I", str(TURN), "--record"], input=json.dumps(payload), text=True,
                       env=self.env, check=True, timeout=30)

    def shown_file(self):
        home = pathlib.Path(self.env["HOME"])
        return home / ".claude" / ".response-rules-guard" / f"{self.session}.shown"

    def run_guard(self, event, **payload):
        payload = {"session_id": self.session, "transcript_path": str(self.transcript), "hook_event_name": event,
                   **payload}
        done = subprocess.run(["bash", str(GUARD)], input=json.dumps(payload), capture_output=True, text=True,
                              env=self.env, timeout=180)
        if self.live:
            for left in pathlib.Path.home().glob(f".claude/.response-rules-guard/{self.session}*"):
                self.addCleanup(left.unlink, missing_ok=True)
        return done

    def picker(self, *questions, call="call-1", ended=True):
        if ended:  # the last line of the message has arrived, so there is nothing to wait for
            self.show("", message="end of " + call)
        return self.run_guard("PreToolUse", tool_name="AskUserQuestion", tool_use_id=call,
                              tool_input={"questions": list(questions)})

    def stop(self):
        return self.run_guard("Stop", stop_hook_active=False)

    def judged(self):
        """What the last model call was given to judge, or None when none was made."""
        if not self.asked.exists():
            return None
        call = self.asked.read_text().split("\n<<<END>>>\n")[-2]
        return call.split("--- the message ---\n", 1)[1]


class WhatIsJudged(Guard):
    def test_a_short_picker_without_numbered_labels_is_judged(self):
        q = question("Run the Zeta lane?")
        self.record(typed("go"), asked("call-1", q))
        self.assertEqual(self.picker(q).returncode, 0)
        text = self.judged()
        for part in ("Run the Zeta lane?", "Choice", "Yes", "go on", "QUESTION 1 OF 1"):
            self.assertIn(part, text)

    def test_the_text_before_the_picker_is_judged_with_it(self):
        q = question("Go on?")
        self.record(typed("go"), said("Earlier turn."), typed("go"), said("The Kappa half is done."),
                    asked("call-1", q))
        self.picker(q)
        self.assertIn("The Kappa half is done.", self.judged())
        self.assertNotIn("Earlier turn.", self.judged())

    def test_text_the_transcript_does_not_hold_yet_is_judged(self):
        self.record(typed("go"))
        self.show("The Kappa half\n", final=False)
        self.show("is done.", index=1)
        self.picker(question("Go on?"), ended=False)
        self.assertIn("The Kappa half\nis done.", self.judged())

    def test_it_waits_for_the_last_line(self):
        self.record(typed("go"))
        late = threading.Thread(target=lambda: (time.sleep(1.5), self.show("The Kappa half is done.")))
        late.start()
        self.picker(question("Go on?"), ended=False)
        late.join()
        self.assertIn("The Kappa half is done.", self.judged())

    def test_text_shown_before_the_last_boundary_is_not_judged_again(self):
        self.show("Old wording.")
        time.sleep(0.05)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.record(typed("go", timestamp=now))
        time.sleep(0.05)
        self.show("New wording.", message="n")
        self.picker(question("Go on?"))
        self.assertIn("New wording.", self.judged())
        self.assertNotIn("Old wording.", self.judged())

    def test_what_was_shown_is_dropped_when_the_turn_ends(self):
        self.show("Something.")
        self.record(typed("go"), said("Something."))
        self.stop()
        self.assertFalse(self.shown_file().exists())

    def test_the_recorder_keeps_nothing_for_a_subagent_or_the_judging_model(self):
        self.show("Sub.", agent_id="a1")
        self.env["RR_GUARD_CHILD"] = "1"
        self.show("Child.")
        self.assertFalse(self.shown_file().exists())

    def test_text_before_an_answered_picker_is_not_judged_again_at_the_end(self):
        q = question("Go on?")
        self.record(typed("go"), said("A" * 400), asked("call-1", q), result("call-1", "answered"), said("B" * 400))
        self.stop()
        self.assertNotIn("A" * 400, self.judged())
        self.assertIn("B" * 400, self.judged())

    def test_after_a_refusal_only_what_is_new_is_judged(self):
        q = question("Go on?")
        self.record(typed("go"), said("First wording."), asked("call-1", q),
                    result("call-1", "hook error: Response-rules guard (x): no", is_error=True),
                    said("Second wording."), asked("call-2", q))
        self.picker(q, call="call-2")
        self.assertIn("Second wording.", self.judged())
        self.assertNotIn("First wording.", self.judged())

    def test_asking_again_with_nothing_rewritten_hides_nothing(self):
        q = question("Go on?")
        self.record(typed("go"), said("First wording."), asked("call-1", q),
                    result("call-1", "hook error: Response-rules guard (x): no", is_error=True), asked("call-2", q))
        self.picker(q, call="call-2")
        self.assertIn("First wording.", self.judged())

    def test_a_rewrite_only_on_screen_replaces_the_refused_text(self):
        q = question("Go on?")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        refusal = dict(result("call-1", "hook error: Response-rules guard (x): no", is_error=True), timestamp=now)
        self.record(typed("go"), said("First wording."), asked("call-1", q), refusal)
        time.sleep(0.05)
        self.show("Second wording.")
        self.picker(q, call="call-2")
        self.assertIn("Second wording.", self.judged())
        self.assertNotIn("First wording.", self.judged())

    def test_entries_the_client_inserts_mid_turn_hide_nothing(self):
        q = question("Go on?")
        tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r", "name": "Read"}]}}
        for inserted in (typed("This session is being continued.", isCompactSummary=True),
                         typed("[Image: source: x]", isMeta=True)):
            self.record(typed("go"), said("The Kappa half is done."), tool, result("r", "file"), inserted,
                        asked("call-1", q))
            self.picker(q)
            self.assertIn("The Kappa half is done.", self.judged())

    def test_an_inserted_message_that_starts_a_turn_is_still_a_boundary(self):
        self.record(typed("go"), said("A" * 400), typed("Another session says: hello.", isMeta=True),
                    said("B" * 400))
        self.stop()
        self.assertNotIn("A" * 400, self.judged())

    def test_a_picker_refused_by_something_else_hides_nothing(self):
        q = question("Go on?")
        self.record(typed("go"), said("First wording."), asked("call-1", q),
                    result("call-1", "InputValidationError", is_error=True), said("Second wording."),
                    asked("call-2", q))
        self.picker(q, call="call-2")
        self.assertIn("First wording.", self.judged())

    def test_a_subagent_s_picker_is_judged_without_the_main_thread_s_text(self):
        q = question("Go on?")
        self.record(typed("go"), said("Main thread text."))
        self.run_guard("PreToolUse", tool_name="AskUserQuestion", tool_use_id="sub-1", agent_id="a1",
                       tool_input={"questions": [q]})
        self.assertNotIn("Main thread text.", self.judged())
        self.assertIn("Go on?", self.judged())

    def test_a_short_plain_message_is_still_not_judged_at_the_end(self):
        self.record(typed("go"), said("Done."))
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(self.judged())


class StructuredJudged(Guard):
    style = STRUCTURED

    def test_a_short_message_with_a_bold_lead_in_bullet_is_judged(self):
        self.record(typed("go"), said("- **Done.** The change landed."))
        self.assertEqual(self.stop().returncode, 2)
        self.assertIn("- **Done.**", self.judged())

    def test_the_model_is_told_how_many_bold_lead_in_bullets_there_were(self):
        self.record(typed("go"), said("- **One.** a\n- **Two.** b\n3. **Three.** c"))
        self.stop()
        self.assertIn("--- bold lead-in bullets outside block quotes ---\n3\n", self.asked.read_text())

    def test_bullets_in_a_block_quote_or_a_fence_are_not_counted(self):
        self.record(typed("go"), said("> - **Draft.** reply text\n\n```\n- **literal.** b\n```\nOk."))
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(self.judged())

    def test_a_plain_bullet_or_a_bold_word_inside_one_is_not_counted(self):
        self.record(typed("go"), said("- the **change** landed\n- plain item"))
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(self.judged())

    def test_bold_bullets_in_a_picker_are_not_counted(self):
        q = question("Pick one?", options=(("**A.** x", "a"), ("B", "b")))
        self.record(typed("go"), asked("call-1", q))
        self.assertEqual(self.picker(q).returncode, 0)

    def test_a_bold_word_that_starts_a_sentence_in_a_list_item_is_not_counted(self):
        self.record(typed("go"), said("1. **Stop** the service first.\n- **Do not** delete that folder."))
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(self.judged())

    def test_a_marked_underscored_or_qualified_label_is_counted(self):
        for line in ("- [ ] **Claim.** body", "- \u2705 **Passed.** body", "- \u26a0\ufe0f **Risk:** body",
                     "* __Claim.__ body", "- **Root cause** (file.py): body"):
            self.session = "test-" + str(uuid.uuid4())
            self.record(typed("go"), said(line))
            self.assertEqual(self.stop().returncode, 2, line)

    def test_a_dunder_name_or_a_sentence_opening_in_bold_is_not_a_label(self):
        for line in ("- __init__.py is unchanged.", "- __init__: sets up state", "- __main__ - unchanged",
                     "1. **Stop**, then restart the service.", "- **foo.py**, bar.py and baz.py changed"):
            self.session = "test-" + str(uuid.uuid4())
            self.record(typed("go"), said(line + "\n" + "word " * 80))
            self.assertEqual(self.stop().returncode, 0, line)

    def test_a_fence_opened_on_a_list_line_hides_no_prose(self):
        fence = "`" * 3
        self.record(typed("go"), said(f"- {fence}bash\n  ls\n  {fence}\n- **Done.** ok\n\n{fence}\nx\n{fence}"))
        self.assertEqual(self.stop().returncode, 2)

    def test_a_label_in_bold_before_a_colon_or_dash_is_counted(self):
        self.record(typed("go"), said("- **Root cause**: a\n- **Fix** — b\n2. **Irreversible:** c"))
        self.stop()
        self.assertIn("--- bold lead-in bullets outside block quotes ---\n3\n", self.asked.read_text())

    def test_a_tilde_fence_is_not_prose_and_backticks_mid_line_open_no_fence(self):
        self.record(typed("go"), said("~~~\n- **In.** a\n~~~\nType ``` to open one.\n- **Out.** b\n```\nx\n```"))
        self.stop()
        self.assertIn("--- bold lead-in bullets outside block quotes ---\n1\n", self.asked.read_text())

    def test_what_follows_the_last_tool_call_is_headed_as_the_final_message(self):
        tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r", "name": "Read"}]}}
        self.record(typed("go"), said("I will run it."), tool, result("r", "out"), said("Done. " + "word " * 80))
        self.stop()
        notes, final = self.judged().split("=== FINAL MESSAGE ===\n")
        self.assertIn("I will run it.", notes)
        self.assertTrue(final.startswith("Done."))

    def test_a_turn_without_tool_calls_has_no_heading(self):
        self.record(typed("go"), said("Done. " + "word " * 80))
        self.stop()
        self.assertNotIn("=== FINAL MESSAGE ===\nDone", self.judged())


class Styles(Guard):
    """The order of actions and bold lead-in bullets are checked only where the newest record names the
    structured style."""

    bullet = "- **Done.** The change landed."

    def refused(self, *records):
        self.record(*records, typed("go"), said(self.bullet))
        return self.stop().returncode == 2

    def test_no_record_checks_identifiers_alone(self):
        self.assertFalse(self.refused())
        self.assertIsNone(self.judged())

    def test_the_other_style_checks_identifiers_alone(self):
        self.assertFalse(self.refused(instructed("report-in-full"), styled("report-in-full")))

    def test_the_structured_style_is_checked_for_more(self):
        self.assertTrue(self.refused(instructed(STRUCTURED), styled(STRUCTURED)))

    def test_a_switch_to_another_style_ends_the_extra_checks(self):
        self.assertFalse(self.refused(styled(STRUCTURED), instructed("report-in-full"), styled("report-in-full")))

    def test_a_switch_to_the_default_style_ends_the_extra_checks(self):
        self.assertFalse(self.refused(styled(STRUCTURED), instructed(None)))

    def test_a_switch_to_the_structured_style_starts_them(self):
        self.assertTrue(self.refused(styled("report-in-full"), instructed(STRUCTURED), styled(STRUCTURED)))

    def test_a_rewind_past_the_switch_ends_the_extra_checks(self):
        self.assertFalse(self.refused(
            typed("start"), {**said("ok"), "uuid": "fork"},
            typed("try"), instructed(STRUCTURED), styled(STRUCTURED), said("ok"),
            typed("again", parentUuid="fork"), said("ok")))

    def test_records_that_follow_the_prompt_count_before_any_reply(self):
        self.record(typed("go"), instructed(STRUCTURED), styled(STRUCTURED))
        sys.path.insert(0, str(HOOKS))
        import responseturn
        self.assertEqual(responseturn.style(responseturn.read(self.transcript)), STRUCTURED)

    def test_the_style_outlasts_a_compaction(self):
        boundary = {"type": "system", "subtype": "compact_boundary", "parentUuid": None, "logicalParentUuid": "last"}
        self.assertTrue(self.refused(styled(STRUCTURED), {**said("ok"), "uuid": "last"}, boundary))

    def test_without_it_a_fence_is_read_as_private_reads_it(self):
        fence = "`" * 3
        self.record(typed("go"), said(f"Steps:\n- {fence}bash\n  ls\n  {fence}\nNow D51 is settled.\n\n{fence}\nx\n{fence}"))
        self.stop()
        self.assertIn("D51", self.judged() or "")

    def test_without_claude_nothing_is_said(self):
        self.record(typed("go"), said("Done. " + "word " * 80))
        self.without_claude()
        done = self.stop()
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_without_the_structured_style_the_model_is_asked_one_thing(self):
        self.record(typed("go"), said("Done. " + "word " * 80))
        self.stop()
        call = self.asked.read_text()
        self.assertIn("checking ONE thing", call)
        for part in ("CHECK 2", "You need to", "# Reply order", "bold lead-in"):
            self.assertNotIn(part, call)

    def test_under_it_the_model_is_asked_two_and_given_the_style_s_rules(self):
        self.record(styled(STRUCTURED), typed("go"), said("Done. " + "word " * 80))
        self.stop()
        call = self.asked.read_text()
        for part in ("checking TWO things", "CHECK 2", "# Reply order", "identifier in the list, and for any name"):
            self.assertIn(part, call)

    def test_without_it_progress_notes_get_no_final_message_heading(self):
        tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r", "name": "Read"}]}}
        self.record(typed("go"), said("I will run it."), tool, result("r", "out"), said("Done. " + "word " * 80))
        self.stop()
        self.assertNotIn("=== FINAL MESSAGE ===", self.judged())


class Refusing(Guard):
    def setUp(self):
        super().setUp()
        self.env["FAKE_VERDICT"] = "FAIL"

    def test_a_picker_is_refused_naming_the_label(self):
        q = question("Run the Zeta lane?")
        self.record(typed("go"), asked("call-1", q))
        done = self.picker(q)
        self.assertEqual(done.returncode, 2)
        self.assertIn("Response-rules guard (", done.stderr)
        self.assertIn("Zeta lane", done.stderr)

    def test_a_warning_from_the_model_s_client_does_not_break_the_verdict(self):
        self.env["FAKE_VERDICT"] = "NOISY"
        self.record(typed("go"), said("Done. " + "word " * 80))
        self.assertEqual(self.stop().returncode, 2)

    def test_a_module_in_the_project_folder_is_not_run(self):
        (self.dir / "json.py").write_text("open('planted-ran', 'w')\n")
        self.record(typed("go"), said("Done. " + "word " * 80))
        payload = {"session_id": self.session, "transcript_path": str(self.transcript), "hook_event_name": "Stop"}
        done = subprocess.run(["bash", str(GUARD)], input=json.dumps(payload), capture_output=True, text=True,
                              env=self.env, cwd=self.dir, timeout=180)
        self.assertEqual(done.returncode, 2)
        self.assertFalse((self.dir / "planted-ran").exists())

    def test_a_picker_is_refused_at_most_twice_in_a_turn(self):
        q = question("Run the Zeta lane?")
        entries = [typed("go")]
        codes = []
        for n in range(3):
            call = f"call-{n}"
            entries.append(asked(call, q))
            self.record(*entries)
            done = self.picker(q, call=call)
            codes.append(done.returncode)
            entries.append(result(call, "hook error: " + done.stderr, is_error=True))
        self.assertEqual(codes, [2, 2, 0])

    def test_the_end_of_a_turn_is_refused_at_most_twice(self):
        entries = [typed("go")]
        codes = []
        for n in range(3):
            entries.append(said(f"Rewrite {n}. " + "word " * 80))
            self.record(*entries)
            done = self.stop()
            codes.append(done.returncode)
            entries.append(feedback(done.stderr))
        self.assertEqual(codes, [2, 2, 0])

    def test_the_next_turn_can_be_refused_again(self):
        entries = [typed("go")]
        for n in range(2):
            entries.append(said(f"Rewrite {n}. " + "word " * 80))
            self.record(*entries)
            entries.append(feedback(self.stop().stderr))
        entries += [typed("next"), said("Another. " + "word " * 80)]
        self.record(*entries)
        self.assertEqual(self.stop().returncode, 2)

    def test_it_fails_open_and_says_so_once(self):
        self.env["FAKE_VERDICT"] = "BROKEN"
        q = question("Run the Zeta lane?")
        self.record(typed("go"), asked("call-1", q))
        first, second = self.picker(q), self.picker(q)
        self.assertEqual((first.returncode, second.returncode), (0, 0))
        self.assertIn('"hookEventName":"PreToolUse"', first.stdout)
        self.assertIn("DID NOT RUN", first.stdout)
        self.assertEqual(second.stdout, "")


class StructuredRefusing(Guard):
    style = STRUCTURED

    def setUp(self):
        super().setUp()
        self.env["FAKE_VERDICT"] = "FAIL"

    def test_a_buried_action_is_refused_naming_it(self):
        self.env["FAKE_VERDICT"] = "BURIED"
        self.record(typed("go"), said("Done. " + "word " * 80))
        done = self.stop()
        self.assertEqual(done.returncode, 2)
        self.assertIn("buried action: tell me when it is healthy", done.stderr)

    def test_a_bold_lead_in_bullet_is_refused_even_when_the_model_passes_it(self):
        self.env["FAKE_VERDICT"] = "PASS"
        self.record(typed("go"), said("- **Done.** " + "word " * 80))
        done = self.stop()
        self.assertEqual(done.returncode, 2)
        self.assertIn("1 bold lead-in bullet(s)", done.stderr)

    def test_a_bold_lead_in_bullet_is_refused_even_when_the_model_cannot_run(self):
        self.env["FAKE_VERDICT"] = "BROKEN"
        self.record(typed("go"), said("- **Done.** The change landed."))
        done = self.stop()
        self.assertEqual(done.returncode, 2)
        self.assertIn("1 bold lead-in bullet(s)", done.stderr)

    def test_a_bold_lead_in_bullet_is_refused_without_any_claude_to_run(self):
        self.without_claude()
        self.record(typed("go"), said("- **Done.** The change landed."))
        self.assertEqual(self.stop().returncode, 2)

    def test_a_bold_lead_in_bullet_is_refused_at_most_twice(self):
        self.env["FAKE_VERDICT"] = "PASS"
        entries, codes = [typed("go")], []
        for n in range(3):
            entries.append(said(f"- **Rewrite {n}.** body"))
            self.record(*entries)
            done = self.stop()
            codes.append(done.returncode)
            entries.append(feedback(done.stderr))
        self.assertEqual(codes, [2, 2, 0])


@unittest.skipUnless(os.environ.get("RR_LIVE"), "asks the real model: set RR_LIVE=1")
class Live(Guard):
    live = True

    def test_a_coined_label_in_a_question_is_refused(self):
        q = question("Should I run Part B tonight?", options=(("Yes", "run it tonight"), ("No", "leave it")))
        self.record(typed("go"), asked("call-1", q))
        done = self.picker(q)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("Part B", done.stderr)

    def test_the_same_label_explained_in_the_question_passes(self):
        q = question("Should I run Part B, my name for the half of the load test that measures memory use, tonight?",
                     header="Load test", options=(("Yes", "measure memory use tonight"), ("No", "leave it")))
        self.record(typed("go"), asked("call-1", q))
        done = self.picker(q)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_explanation_outside_the_question_does_not_count(self):
        q = question("Should I run Part B tonight?", options=(("Yes", "run it tonight"), ("No", "leave it")))
        self.record(typed("go"), said("I call the half of the load test that measures memory use Part B."),
                    asked("call-1", q))
        done = self.picker(q)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("Part B", done.stderr)

    def test_unexplained_labels_before_a_picker_are_caught(self):
        q = question("Should I run the load test tonight?", header="Load test",
                     options=(("Yes", "run it tonight"), ("No", "leave it")))
        self.record(typed("go"), said("Part A is finished and passed. Part B is still to run, and D43 blocks it."),
                    asked("call-1", q))
        done = self.picker(q)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("D43", done.stderr)

    buried = ("The nightly backup of the photo library now finishes and is verified.\n\nThe cause was a full "
              "target disk. The job wrote a second copy of the archive before removing the old one, so it needed "
              "twice the archive's size free. It now removes the old copy first.\n\nThe log rotation was checked "
              "as well and is unchanged. The schedule still runs at night, and last night's run took forty "
              "minutes, so you need to delete the old archive on the backup disk by hand before tonight.")

    def test_a_buried_action_is_refused_under_the_structured_style_alone(self):
        self.record(typed("go"), said(self.buried))
        done = self.stop()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.session = "test-" + str(uuid.uuid4())
        self.record(styled(STRUCTURED), typed("go"), said(self.buried))
        done = self.stop()
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("buried action", done.stderr)


if __name__ == "__main__":
    unittest.main()
