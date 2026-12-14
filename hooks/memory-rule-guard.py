"""PreToolUse hook for Write|Edit: refuse a memory file that breaks "Memory records the work, not
the person" (~/.claude/CLAUDE.md). See memoryrule.py.

Exits 0 silently, with no model call, unless MEMORY_RULE_CHILD is unset and the target is a memory
file (~/.claude/projects/<project>/memory/*.md). Judges the file as it would be after the call.
A failed or timed-out judgement allows the write and is logged to ~/.local/state/memory-rule/guard.log.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memoryrule  # noqa: E402


def after_text(tool, ti, path):
    """The file's text after the call, or None when the call will fail by itself."""
    if tool == "Write":
        return ti.get("content")
    if tool == "Edit":
        try:
            current = open(path, encoding="utf-8").read()
        except OSError:
            return None
        old, new = ti.get("old_string"), ti.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str) or old not in current:
            return None
        return current.replace(old, new) if ti.get("replace_all") else current.replace(old, new, 1)
    return None


def main():
    if os.environ.get("MEMORY_RULE_CHILD"):
        return
    try:
        data = json.load(sys.stdin)
        tool, ti = data.get("tool_name"), data.get("tool_input") or {}
        path = ti.get("file_path")
        if tool not in ("Write", "Edit") or not isinstance(path, str):
            return
        path = os.path.expanduser(path)
        if not memoryrule.is_memory_path(path):
            return
        text = after_text(tool, ti, path)
    except Exception:
        return
    if not isinstance(text, str):
        return
    v = memoryrule.judge(text)
    if "error" in v:
        memoryrule.log({"path": path, "tool": tool, "error": v["error"]})
        return
    memoryrule.log({"path": path, "tool": tool, "verdict": "deny" if v["violates"] else "allow",
                    "offending_text": v["offending_text"]})
    if not v["violates"]:
        return
    reason = (f"This memory breaks the user's rule \"Memory records the work, not the person\" "
              f"(user-wide ~/.claude/CLAUDE.md): memory never records the user's conduct (a suggestion "
              f"declined, a question asked, a disagreement, a mood, a mistaken belief, blame), only what "
              f"helps future work.\nOffending text: {v['offending_text']!r}\n"
              f"Checker's reason: {v['reason']}\n"
              f"Rewrite the memory without that clause and write it again; if nothing but that clause "
              f"remains, do not write the memory at all.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


main()
