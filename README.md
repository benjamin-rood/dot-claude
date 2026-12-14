# dot-claude (public edition)

A user-level Claude Code configuration (`~/.claude`) built around one idea: **a rule that matters is enforced by a
mechanism, not by prose.** Each hook here exists because a written rule was ignored in practice, and each one is
small, plain Python or shell, with tests where the logic is non-trivial.

This is an extract of a working private configuration, published as a reference to read, copy from and adapt. It is
not a turnkey product: the thresholds are starting values and the hooks assume Linux.

The author's Agent Skills (planning, progress updates, crash diagnosis) are a separate public repository:
[agent-skills](https://github.com/benjamin-rood/agent-skills). They load from `~/.claude/skills/`, so they sit beside
this configuration, and this repository does not carry them.

## What is in it

| Piece | What it enforces |
|---|---|
| `hooks/response-rules-guard.sh`, `responseturn.py` + `rules/response-rules.md` + `output-styles/report-in-full.md`, `report-in-full-structured.md` | A Stop hook: a reply that carries a bare identifier or coined name it never explained is sent back for a rewrite (at most twice a turn). Under the second output style, which fixes the order of a reply and its styling, so is one that buries a request to the reader inside a bullet or a trailing paragraph, or uses bold lead-in bullets (`- **Claim.** body`). The scripts can also check multiple-choice questions, but that is not registered: it refused too many. |
| `hooks/unattended-tripwire.py` | Ten hours after your last message every tool call is refused until you send another: a bound on unattended runs. |
| `hooks/disk-floor.py`, `diskspace.py`, `disk-watchdog.py` (+ `systemd/disk-watchdog.service`) | Free-space floors on `/` and `/tmp`: below one, writing tools become permission prompts and a watchdog pauses runaway writers. |
| `hooks/memory-floor.py`, `loadstate.py`, `loadalarm.py`, `loadalarm-notify.py`, `bin/load-check` | A load guard: while memory, memory pressure or CPU pressure is past a limit, heavy tool calls become permission prompts that carry the numbers; an alert system and an investigation brief follow. |
| `hooks/handoff-nudge.py`, `statusline-command.sh` | At 65% of the auto-compact window the session is told to write a handoff file, so you can `/clear` and continue cold. |
| `hooks/memory-rule-guard.py`, `memoryrule.py`, `memory-sweep.py` (+ timer) | A model-judged check that memory files record the work, not the person. |
| `bin/secret-scan`, `git-hooks/` | gitleaks on every push (and optionally every commit), failing closed. |
| `CLAUDE.md` | The instructions that go with them: the ethos, the working rules, and a "what runs automatically" section so nothing surprises you. |
| `settings.example.json` | The hook registrations, ready to merge into your own `settings.json`. |

## Using it

Nothing here should be installed blind. Read a hook, then take it:

```
git clone https://github.com/benjamin-rood/dot-claude ~/dot-claude-reference
cp ~/dot-claude-reference/hooks/disk-floor.py ~/.claude/hooks/      # one hook at a time
# then merge the matching entry from settings.example.json into ~/.claude/settings.json
```

Several hooks assume Linux (`/proc`, PSI pressure files, systemd user units); `bin/load-check` has an untested macOS
branch. The model-judged hooks call `claude -p` and so spend tokens. Run the tests with
`python3 -I -m unittest discover -s hooks -p 'test_*.py'`.

Three files are read from fixed places, not from `hooks/`: `rules/response-rules.md` goes in `~/.claude/rules/`, where
Claude Code loads it into every session as a rule and the response-rules guard reads it, and without it the guard
silently does nothing; `output-styles/report-in-full.md` goes in `~/.claude/output-styles/` for the `outputStyle`
setting in `settings.example.json` to find it, and `report-in-full-structured.md` goes beside it for anyone who selects
that style (the guard reads it there). Test fixtures use
placeholder home paths; the hooks themselves use `~` and `$HOME`.

## How this repository is made

It is generated from a private configuration repository by an export script that takes an allowlist of files,
replaces personal values, refuses to write anything that still matches a list of private strings, and commits the
result as one commit. That commit is the whole history: each export replaces it, and it is published by
force-push, so no earlier version and no private commit is ever reachable from it.

## Notes for a stranger

- **The coordinator** in the load-guard files is whichever session you leave running
  `python3 -I ~/.claude/hooks/loadalarm.py watch` under its Monitor tool, and the investigation brief sends its report
  to the session named `coordinator`, so name that session so. It is told of each alert and
  acknowledges it by creating an empty file in `~/.local/state/loadguard/ack/`; with no coordinator, an
  investigation session (`hooks/load-investigation-brief.md`) is launched in the background instead. Its step on a
  memory recorder applies only if you keep one.
- **Secret scanning** needs `gitleaks` on your PATH and `git config --global core.hooksPath ~/.claude/git-hooks/global`.
- The background-launch and `claude agents` features need a recent Claude Code. The load guard can start a background
  Sonnet session (`claude --bg`) to investigate an unacknowledged alert, at most one an hour; that spends tokens.
- The identifier patterns in `hooks/responseturn.py` (decision, finding, phase and spec numbers and the like)
  are one author's starting list; prune them to your own conventions, since a pattern such as a two-digit dotted number
  can also match a version number.
- `systemd/memory-sweep.service` sets a `PATH`; add the directory that holds your `claude` binary if it is not on it.

Licence: MIT.
