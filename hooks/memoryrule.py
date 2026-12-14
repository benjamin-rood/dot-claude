"""The memory rule (~/.claude/CLAUDE.md, "Memory records the work, not the person"), shared by
memory-rule-guard.py and memory-sweep.py.

The rule's text is never copied here: `rule_text` reads the section from CLAUDE.md at call time, so
the file the operator edits is the one source of truth. `judge` asks a model whether one memory
file's text breaks it. The prompt wording and schema were tested on sample memory files with planted breaches.

The child `claude -p` runs with MEMORY_RULE_CHILD=1 so that its own tool calls never re-enter the
guard, with no tools, no session persistence and --safe-mode.
"""
import glob
import json
import os
import pathlib
import subprocess
import time

CLAUDE_MD = pathlib.Path.home() / ".claude" / "CLAUDE.md"
HEADING = "## Memory records the work, not the person"
MODEL = "claude-sonnet-5-5"
TIMEOUT = 90
PROJECTS = pathlib.Path.home() / ".claude" / "projects"
LOG_DIR = pathlib.Path.home() / ".local" / "state" / "memory-rule"
SCHEMA = json.dumps({"type": "object", "properties": {
    "violates": {"type": "boolean"},
    "reason": {"type": "string"},
    "offending_text": {"type": "string"}},
    "required": ["violates", "reason", "offending_text"]})


def rule_text():
    """The section's body: the lines after the heading up to the line starting `**Why.**`.
    Raises LookupError when the heading, or a body, is not found."""
    lines = CLAUDE_MD.read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index(HEADING)
    except ValueError:
        raise LookupError(f"section {HEADING!r} not found in {CLAUDE_MD}") from None
    body = []
    for line in lines[start + 1:]:
        if line.startswith("**Why.**") or line.startswith("## "):
            break
        body.append(line)
    text = "\n".join(body).strip()
    if not text:
        raise LookupError(f"section {HEADING!r} in {CLAUDE_MD} has no body")
    return text


def prompt_for(rule, body):
    return ('The rule (written by the user, in the first person, in their own instructions to the '
            'assistant): "Memory records the work, not the person."\n\n' + rule +
            "\n\nHere is one memory file. Does it break the rule above? "
            "Answer violates=true only if some part of it records the user's conduct rather than the work. "
            "A rule about how to work that quotes the user's own words as its reason does not break it. "
            "offending_text quotes the part that breaks it, or is empty.\n\n<memory-file>\n"
            + body + "\n</memory-file>")


def judge(text):
    """{violates, reason, offending_text} for one memory file's text, or {error: ...}."""
    try:
        rule = rule_text()
    except (LookupError, OSError) as e:
        return {"error": f"rule not available: {e}"}
    env = dict(os.environ, MEMORY_RULE_CHILD="1")
    try:
        r = subprocess.run(["claude", "-p", "--model", MODEL, "--tools", "",
                            "--no-session-persistence", "--safe-mode", "--output-format", "json",
                            "--json-schema", SCHEMA],
                           input=prompt_for(rule, text), capture_output=True, text=True,
                           timeout=TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return {"error": f"timeout after {TIMEOUT}s"}
    except OSError as e:
        return {"error": f"cannot run claude: {e!r}"}
    try:
        out = json.loads(r.stdout)
        if isinstance(out, list):  # this Claude Code prints every event; the result is the last
            out = [e for e in out if e.get("type") == "result"][-1]
        v = out.get("structured_output") or json.loads(out["result"])
        return {"violates": bool(v["violates"]), "reason": str(v.get("reason", "")),
                "offending_text": str(v.get("offending_text", ""))}
    except Exception as e:
        return {"error": f"unreadable verdict: {e!r}; exit {r.returncode}; stdout tail "
                         f"{r.stdout[-200:]!r}; stderr tail {r.stderr[-200:]!r}"}


def memory_files():
    """Every memory file: ~/.claude/projects/<project>/memory/*.md, MEMORY.md included, sorted."""
    return sorted(glob.glob(str(PROJECTS / "*" / "memory" / "*.md")))


def is_memory_path(path):
    """True when path is a .md file directly in a folder named `memory` that sits directly in a
    project folder under ~/.claude/projects/."""
    p = pathlib.Path(os.path.realpath(path))
    projects = pathlib.Path(os.path.realpath(PROJECTS))
    return (p.suffix == ".md" and p.parent.name == "memory"
            and p.parent.parent.parent == projects)


def log(row):
    """Append one JSON line to guard.log. Never raises."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "guard.log", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}) + "\n")
    except OSError:
        pass
