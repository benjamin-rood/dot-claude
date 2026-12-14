#!/usr/bin/env python3
"""What the response-rules guard judges, worked out from a hook's payload and the session's transcript.

Read by hooks/response-rules-guard.sh, which does the judging. The payload comes on standard input; printed are
the event, the session, the turn (what the limit on refusals counts against), a hash of the text, the numbered
labels found (joined with "|"), the number of bold lead-in bullets outside block quotes, whether the session's
output style is the structured one (1 or 0), and, after a line "<<<TEXT>>>", the text to judge. Nothing is printed
when there is nothing to judge.

Two events. At Stop, the text is what the assistant has written since the operator last acted or was last shown a
refusal; under the structured style, where tool calls came between, what followed the last one is headed
"=== FINAL MESSAGE ===". At PreToolUse for AskUserQuestion, it is that text and every question of the call, each set apart because
the operator may see one dialog with nothing else on the screen. A turn does not stop at a question, so this is the
only moment the questions, and the text before them, can be checked before the operator has to answer.

Run with --record, this is the MessageDisplay hook that keeps the lines shown on screen: the transcript does not
yet hold the text written just before a question when the question's check runs.
"""
import datetime
import hashlib
import json
import os
import pathlib
import re
import sys
import time

# starts every refusal the guard writes: how its own refusals are recognised in a transcript
MARK = "Response-rules guard ("
FEEDBACK = "Stop hook feedback:"
# the longest a question's check waits for the last line shown before it
WAIT_SECONDS = 4
# the output style whose sessions are also checked for the order of actions and for bold lead-in bullets
STRUCTURED = "report-in-full-structured"
# at Stop, a message shorter than this with no numbered label (and, under the structured style, no bold lead-in
# bullet) is not judged
SHORT = 300
# a list item that opens with a bold claim or label, after a checkbox or status mark at most: the bold span ends in
# punctuation, or punctuation follows it, perhaps after a parenthesis. A bold word that is part of the sentence
# ("1. **Stop** the service", "**Stop**, then restart") is not one. Underscores count only with the punctuation
# inside, so that "__init__: ..." is a name.
BOLD_BULLET = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+(?:(?:\[[ xX]\]|[\u2100-\u2bff\U0001f300-\U0001faff]\ufe0f?)\s*)?"
                         r"(?:\*\*(?:(?!\*\*).)+?(?:[.:!?]\*\*|\*\*(?:\s*\([^)\n]*\))?\s*(?:[.:—–]|-\s))"
                         r"|__(?:(?!__).)+?[.:!?]__)")
# a fenced block under the structured style: opened on its own line or a list item's, closed by the character that
# opened it, at the same length or longer
FENCE = re.compile(r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?((`|~)\2{2,})[^`\n]*\n(?:.*?\n)??[ \t]*\1\2*[ \t]*$", re.M | re.S)
# and in every other session
PLAIN_FENCE = re.compile(r"```.*?```", re.S)
FINAL = "=== FINAL MESSAGE ==="
PATTERNS = [
    r"\bD\d{1,3}\b", r"\bA\d{1,2}\b", r"\bF\d{1,2}\b", r"\bE\d{1,2}\b", r"\bG0\.\d\b",
    r"\bG\d{1,2}\b", r"\bPP\d\b", r"\bPG\d\b", r"\bP\d{1,2}\b", r"\bQ\d{1,2}\b", r"\bOQ\d\b",
    r"\bESC\d\b", r"\bS[1-9]\b", r"\bW[1-9]\b", r"\bSpec \d{2}\b", r"\bPhase \d(?:\.\d)?\b",
    r"\bGate \d(?:\.[AB])?\b", r"\bPart [0-9A-O]{1,2}\b", r"\bAppendix [A-E]\b",
    r"(?<![\d.])\d{2}\.\d{1,2}(?![\d.])",
]


def blocks(entry):
    content = (entry.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def read(path):
    """The main thread's transcript entries."""
    entries = []
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # the last line may be half written
            if isinstance(entry, dict) and not entry.get("isSidechain"):
                entries.append(entry)
    return entries


def branch(entries):
    """The entries of the conversation the session is on, oldest first: the last message or attachment and what it
    descends from. The style's records follow the prompt, so they are on the branch before any reply is written.
    A rewind leaves the abandoned entries in the file. A compaction starts a new chain that names the old one."""
    known = {e["uuid"]: e for e in entries if e.get("uuid")}
    entry = next((e for e in reversed(entries)
                  if e.get("uuid") and e.get("type") in ("user", "assistant", "attachment")), None)
    chain = []
    while entry:
        chain.append(entry)
        entry = known.pop(entry.get("parentUuid") or entry.get("logicalParentUuid"), None)
    return chain[::-1]


def style(entries):
    """The output style last recorded on the session's branch, "" for the default style or when nothing is recorded. Claude
    Code writes "output_style" with the name, and "output_style_instructions" with the name and prompt, or with null
    on a switch to the default style, which writes no "output_style": the newest of either counts. The format is
    Claude Code's own (seen in 2.1.347)."""
    name = ""
    for entry in branch(entries):
        if entry.get("type") != "attachment":
            continue
        record = entry.get("attachment") or {}
        if record.get("type") == "output_style":
            name = record.get("style") or ""
        elif record.get("type") == "output_style_instructions":
            name = (record.get("style") or {}).get("name", "")
    return name


def calls(entries):
    """The ids of the AskUserQuestion calls."""
    return {b.get("id") for e in entries if e.get("type") == "assistant" for b in blocks(e)
            if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion"}


def boundary(entry, asked):
    """None, or whether the text before this entry is done with: "turn" when the operator acted (typed, or
    answered a question), "refusal" when the guard sent the text back. Only "turn" starts a new count of refusals.
    """
    if entry.get("type") != "user":
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return "refusal" if entry.get("isMeta") and content.startswith(FEEDBACK) else "turn"
    results = [b for b in blocks(entry) if b.get("type") == "tool_result"]
    if not results:
        return "turn" if any(b.get("type") == "text" for b in blocks(entry)) else None
    for result in results:
        if result.get("tool_use_id") in asked:
            if not result.get("is_error"):
                return "turn"  # answered
            if MARK in json.dumps(result.get("content")):
                return "refusal"
    return None


def moment(entry):
    """An entry's time in seconds, 0 when it has none."""
    try:
        return datetime.datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError):
        return 0


def texts(entries):
    """The text the assistant wrote in these entries."""
    return [b["text"] for e in entries if e.get("type") == "assistant" for b in blocks(e)
            if b.get("type") == "text" and b.get("text", "").strip()]


def joined(entries):
    return "\n\n".join(texts(entries)).strip()


def since_boundary(entries, found=()):
    """(the turn's id, the entries since the last boundary, that boundary's time). `found` is
    the rows of what was shown, for text the transcript does not hold yet.

    A refusal is a boundary only once something new has been written after it: a question asked again with nothing
    rewritten is still judged with the text it was refused for. An entry the client inserts into the middle of a
    turn (a context summary, a note about an image or a skill) follows a tool call or result, and is not the
    operator acting.
    """
    asked = calls(entries)
    turn, start, since = "", 0, 0
    refused, after_tool = None, False  # a refusal not yet written past: (where it is, when)
    for n, entry in enumerate(entries):
        if entry.get("type") not in ("user", "assistant"):
            continue
        inserted = bool(entry.get("isMeta") or entry.get("isCompactSummary"))
        kind = boundary(entry, asked)
        if kind == "turn" and not (inserted and after_tool):
            turn, start, since, refused = entry.get("uuid", ""), n + 1, moment(entry), None
        elif kind == "refusal":
            refused = (n + 1, moment(entry))
        elif refused and texts([entry]):
            (start, since), refused = refused, None
        if not inserted:
            after_tool = any(b.get("type") in ("tool_use", "tool_result") for b in blocks(entry))
    if refused and messages(found, refused[1]):
        start, since = refused
    return turn, entries[start:], since


def headed(entries):
    """The text of a turn that has ended. What was written before its last tool call is progress notes, already
    read; what followed is headed FINAL, the one part whose order is judged."""
    last = max((n for n, e in enumerate(entries)
                if any(b.get("type") in ("tool_use", "tool_result") for b in blocks(e))), default=-1)
    notes, final = joined(entries[:last + 1]), joined(entries[last + 1:])
    return f"{notes}\n\n{FINAL}\n{final}" if notes else final


def dialogs(questions):
    """Each question of a call as the operator sees it, set apart from the others."""
    parts = []
    for n, q in enumerate(questions, 1):
        lines = [f"=== QUESTION {n} OF {len(questions)}: a dialog, judged on its own ===",
                 f"Heading: {q.get('header', '')}", str(q.get("question", ""))]
        for option in q.get("options") or []:
            lines.append(f"- {option.get('label', '')}: {option.get('description', '')}")
            if option.get("preview"):
                lines.append(str(option["preview"]))
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def prose(text, structured):
    """The text without its fenced blocks: those are commands and paths."""
    return (FENCE if structured else PLAIN_FENCE).sub(" ", text)


def numbered(text, structured):
    """The numbered labels in the prose."""
    plain = prose(text, structured)
    return list(dict.fromkeys(m.group(0) for p in PATTERNS for m in re.finditer(p, plain)))


def bold_bullets(text):
    """How many lines of the prose are bold lead-in bullets ("- **Claim.** body"). A block quote is a reply draft
    shown for approval and is not counted: a quoted line begins with ">", which the pattern does not match."""
    return sum(1 for line in prose(text, True).splitlines() if BOLD_BULLET.match(line))


def record(payload):
    """MessageDisplay: keep the lines just shown. Transcripts hold an assistant message only after the hooks of its
    tool calls have run, so this is how a question's check sees the text written just before it."""
    if os.environ.get("RR_GUARD_CHILD") or payload.get("agent_id"):
        return
    row = {"at": time.time(), "message": payload.get("message_id"), "index": payload.get("index", 0),
           "final": bool(payload.get("final")), "text": payload.get("delta", "")}
    path = shown_path(payload.get("session_id") or "nosession")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "w", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")


def shown_path(session):
    return pathlib.Path.home() / ".claude" / ".response-rules-guard" / f"{session}.shown"


def rows(path):
    try:
        return read(path)
    except FileNotFoundError:
        return []


def shown(session, started, seconds):
    """The rows of what was shown, once the current message's last line is among them, or as they are when the
    time is up. A message's last line is sent when the message ends, which is after its question's check has
    started; a question with no text before it sends nothing, so only the time ends that wait."""
    deadline = time.monotonic() + seconds
    while True:
        found = rows(shown_path(session))
        if any(r.get("final") and r.get("at", 0) >= started - 0.5 for r in found) or time.monotonic() > deadline:
            return found
        time.sleep(0.1)


def messages(found, since):
    """The text of each message shown after the time `since`, oldest first."""
    parts = {}
    for r in sorted((r for r in found if r.get("at", 0) > since), key=lambda r: (r["at"], r.get("index", 0))):
        parts.setdefault(r.get("message"), []).append(r.get("text", ""))
    return [text for text in ("".join(p).strip() for p in parts.values()) if text]


def judged(payload):
    """(the turn's id, the text to judge, whether the session's style is the structured one) for one hook payload;
    the text is empty when there is nothing."""
    path = payload.get("transcript_path", "")
    session = payload.get("session_id") or "nosession"
    if payload.get("hook_event_name") != "PreToolUse":
        everything = read(path)
        structured = style(everything) == STRUCTURED
        turn, entries, _ = since_boundary(everything)
        text = joined(entries)
        shown_path(session).unlink(missing_ok=True)  # the turn is over: what was shown is in the transcript
        plain = len(text) < SHORT and not numbered(text, structured) and not (structured and bold_bullets(text))
        return turn, "" if plain else headed(entries) if structured else text, structured
    started = time.time()
    questions = (payload.get("tool_input") or {}).get("questions") or []
    if not questions:
        return "", "", False
    if payload.get("agent_id"):  # a subagent: the transcript's text is the main thread's, not its own
        everything = read(path)
        turn, before = since_boundary(everything)[0], ""
    else:
        found = shown(session, started, WAIT_SECONDS)
        everything = read(path)
        turn, entries, since = since_boundary(everything, found)
        before = joined(entries)
        late = [text for text in messages(found, since) if text not in before]
        before = "\n\n".join(filter(None, [before, *late]))
    if before:
        before = f"=== TEXT WRITTEN BEFORE THE QUESTION ===\n{before}\n\n"
    return turn, before + dialogs(questions), style(everything) == STRUCTURED


def main():
    payload = json.load(sys.stdin)
    if sys.argv[1:] == ["--record"]:
        record(payload)
        return
    turn, text, structured = judged(payload)
    if text:
        print(payload.get("hook_event_name") or "Stop")
        print(payload.get("session_id") or "nosession")
        print(turn)
        print(hashlib.sha1(text.encode()).hexdigest()[:12])
        print("|".join(numbered(text, structured)))
        print(bold_bullets(text) if structured and payload.get("hook_event_name") != "PreToolUse" else 0)
        print(int(structured))
        print("<<<TEXT>>>")
        print(text)


if __name__ == "__main__":
    main()
