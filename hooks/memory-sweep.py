"""Judge every memory file against "Memory records the work, not the person" (~/.claude/CLAUDE.md),
four at a time. Writes ~/.local/state/memory-rule/sweep-YYYY-MM-DD.jsonl and, when anything is
flagged (or every judgement failed), sends one desktop notification. Never edits or deletes a memory.
Run daily by ~/.claude/systemd/memory-sweep.timer.
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memoryrule  # noqa: E402


def one(path):
    try:
        text = open(path, encoding="utf-8").read()
    except OSError as e:
        return {"file": path, "verdict": "error", "error": f"cannot read: {e!r}"}
    v = memoryrule.judge(text)
    if "error" in v:
        return {"file": path, "verdict": "error", "error": v["error"]}
    return {"file": path, "verdict": "violates" if v["violates"] else "ok", "reason": v["reason"],
            "offending_text": v["offending_text"]}


def clip(s, n):
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 1] + "…"


def notify(summary, body):
    try:
        subprocess.run(["notify-send", "-a", "memory-rule", "-u", "normal", "--", summary, body],
                       timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"notify-send failed: {e!r}", file=sys.stderr)


def main():
    files = memoryrule.memory_files()
    memoryrule.LOG_DIR.mkdir(parents=True, exist_ok=True)
    report = memoryrule.LOG_DIR / f"sweep-{time.strftime('%Y-%m-%d')}.jsonl"
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(one, files))
    with open(report, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    flagged = [r for r in rows if r["verdict"] == "violates"]
    errors = [r for r in rows if r["verdict"] == "error"]
    print(f"{len(rows)} files, {len(flagged)} flagged, {len(errors)} errors; report {report}")
    if rows and len(errors) == len(rows):
        notify("Memory sweep failed", f"Every one of {len(rows)} judgements errored. First: "
               + clip(errors[0].get("error", ""), 200))
    elif flagged:
        root = str(memoryrule.PROJECTS) + "/"
        lines = [f"{r['file'].removeprefix(root)}: {clip(r['offending_text'] or r['reason'], 140)}"
                 for r in flagged[:8]]
        if len(flagged) > 8:
            lines.append(f"... and {len(flagged) - 8} more (see {report})")
        notify(f"Memory sweep: {len(flagged)} memory file(s) record the person", "\n".join(lines))


main()
