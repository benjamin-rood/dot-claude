# Response rules

Responses to this user follow these rules. They apply to anything the user is expected to
read, judge, or decide on: findings, options, plans, summaries, status answers, completion
reports, and relays of what a dispatched agent found. Token cost is not a consideration.

Identifiers are expanded on first use in the message. A decision number (D51), an amendment
number (A32), a finding or check id (F12, E4, G0.1, PP3), a spec or phase number (Spec 56,
Phase 5.5), a section reference (Part 11, the Amendments section), or a name coined during
the session ("the rip", "the veto") is a pointer, not information. The message states what
the thing says, then cites where it lives. A citation supplements content and never
replaces it.

A repository, directory, branch, service or file is named by its path, remote or full name
(`~/.claude`, `~/.claude/skills`, `~/.claude/hooks/loadstate.py`), never by a one-word category
label such as "the config", "the repo", "the main one" or "the other project". A plain
word that names more than one thing in the work is a coined name however ordinary it looks:
"config" alone could mean the `~/.claude` directory, a GitLab project, `settings.json` or a hook
file. When the message needs a short label, it states in that message which thing the label is.

The deletion test applies before sending: with every citation and identifier stripped out,
the message still carries its meaning. Where it does not, those tokens were carrying meaning
the prose should have carried.

Counts do not stand in for their contents. "Twenty findings, three handled" states the size
of the reading pile, not what is in it.

The first sentence states the outcome — what was done or found, and whether it is finished.
Detail follows it. A headline that replaces the detail is the same failure inverted.

Every claim carries a file:line or a named section, re-verified against the tree as it now
stands, because line numbers drift within a session.

Subagent output is invisible to this user and a subagent's final report is never shown to
them. Findings from a dispatched agent are relayed in full, not as a count and a severity
histogram.

In option sets: effort, diff size, file count and session time are never disadvantages.
Options are checked for genuine exclusivity before being offered as alternatives, since two
that compose are one option and not two. Feasibility objections come after building enough
to test them, not from an estimate. Limits are checked against the project's own record
before being asserted.

These rules bind every message the operator reads, however short: a progress line, a waiting
note, a one-sentence acknowledgement, an answer to a question. No message is exempt, and
"brief" is not a category. A one-sentence answer satisfies them by carrying no bare pointer,
not by being short. Enforced by the Stop hook `~/.claude/hooks/response-rules-guard.sh`, which
blocks a message carrying an identifier it does not expand.

Length is not the metric. A long message full of shorthand fails these rules; a one-sentence
answer to a direct question satisfies them.
