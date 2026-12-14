#!/usr/bin/env bash
# The enforcement layer for ~/.claude/rules/response-rules.md: a Stop hook. It can also run as a PreToolUse
# hook on AskUserQuestion; that is not registered, because judging each dialog alone refused most of them.
#
# WHY A HOOK. The rules are in the system prompt on every turn (the report-in-full output
# style), and a model can still ship messages carrying bare identifiers. A rule the model reads is
# advisory. A Stop hook fires whether the model likes it or not, and a block hands the
# failure back so the message is rewritten before the operator reads it.
#
# WHAT IT CHECKS. At Stop, the text the assistant wrote since the operator last acted. Before an
# AskUserQuestion dialog is shown, that text and every question, header and option of the call, each
# question judged as standing alone: a turn does not stop at a question, so this is the only moment they
# can be checked before the operator has to answer. hooks/responseturn.py works out what is to be judged;
# this file judges it. Two halves: (1) a deterministic scan for pointer-shaped tokens (decision, amendment,
# finding, check, gate, probe, queue, stream, workflow, spec, phase, part, appendix and task numbers) and for
# bold lead-in bullets ("- **Claim.** body") outside block quotes; (2) when any are present, or the message is
# long enough to carry a coined name, or a question is about to be shown, one structured-output model call
# asking two things of a message: whether each token and any session-coined name has its meaning stated IN
# THIS MESSAGE, and whether every action it asks of the operator sits in the opening part rather than buried
# in a bullet, a parenthesis or the end of a detail paragraph. An enum verdict cannot be prose-wrapped. A bold
# lead-in bullet fails a message whatever the model says.
#
# THE SECOND CHECK AND THE BOLD BULLETS apply only to a session whose recorded output style is
# report-in-full-structured. Every other session, the default style and an unrecorded one included, is checked
# for identifiers alone.
#
# EXIT 2 BLOCKS. With the unexpanded tokens on stderr it blocks the turn (Stop) or the question
# (PreToolUse) and feeds the list back to the model. Silence is the pass.
#
# LOOP CONTROL. A rewrite IS re-checked — that is the enforcement — but at most two blocks per turn, the
# two events together, tracked per session under a state dir, so a message the model cannot fix does not
# trip the platform's consecutive-block cap. A turn lasts until the operator types or answers: the guard's
# own refusals do not start a new one.
#
# FAILS OPEN, NOT SILENTLY. If the CLI is missing, offline, or returns no parseable
# verdict, the hook says so once per session (a note is itself a block, so once) and is
# silent thereafter. The operator can see "the guard is not running" without every turn
# being wedged.
#
# RECURSION GUARD IS LOAD-BEARING. The child `claude -p` would fire this hook on its own
# Stop. RR_GUARD_CHILD breaks that. The child also runs from a scratch directory outside
# any repository so that no project's Stop hooks load inside it.
set -uo pipefail

[ -n "${RR_GUARD_CHILD:-}" ] && exit 0

rules="$HOME/.claude/rules/response-rules.md"
[ -r "$rules" ] || exit 0

# --- (1) what is to be judged, and the deterministic scan ---------------------------------------
scan="$(python3 -I "$(dirname "${BASH_SOURCE[0]}")/responseturn.py")" || exit 0
[ -n "$scan" ] || exit 0
# without claude there is nothing to ask and only a counted bold bullet to refuse
command -v claude >/dev/null 2>&1 || [ "$(printf '%s' "$scan" | sed -n 6p)" != 0 ] || exit 0
event="$(printf '%s' "$scan" | sed -n 1p)"
sid="$(printf '%s' "$scan" | sed -n 2p)"
turn_id="$(printf '%s' "$scan" | sed -n 3p)"
msg_hash="$(printf '%s' "$scan" | sed -n 4p)"
tokens="$(printf '%s' "$scan" | sed -n 5p)"
bold_bullets="$(printf '%s' "$scan" | sed -n 6p)"
structured="$(printf '%s' "$scan" | sed -n 7p)"
text="$(printf '%s' "$scan" | sed '1,/^<<<TEXT>>>$/d')"

# --- loop control ---------------------------------------------------------------------------
state_dir="$HOME/.claude/.response-rules-guard"; mkdir -p "$state_dir" 2>/dev/null || true
state="$state_dir/${sid:-nosession}"
blocks=0
if [ -f "$state" ]; then
  prev_turn="$(sed -n 1p "$state")"; prev_blocks="$(sed -n 2p "$state")"; prev_hash="$(sed -n 3p "$state")"
  [ "$prev_turn" = "$turn_id" ] && blocks="${prev_blocks:-0}"
  # an unchanged message was already judged; a question asked again unchanged is refused again
  [ "$event" = Stop ] && [ "$prev_turn" = "$turn_id" ] && [ "$prev_hash" = "$msg_hash" ] && [ "${prev_blocks:-0}" -gt 0 ] && exit 0
fi
[ "$blocks" -ge 2 ] && exit 0
notified="$state_dir/${sid:-nosession}.notified"

# --- (2) the model call ---------------------------------------------------------------------
# Two checks under the structured style, one otherwise; the test of identifiers is the same text in both.
read -r -d '' identifiers <<'IDENTIFIERS' || true
The test, applied token by token: for each identifier in the list, and for any name the
message uses as though the reader watched it being coined ("the rip", "the veto", "the delta
pass"), is WHAT IT REFERS TO stated in this same message — what the decision decided, what the
amendment changed, what the finding claims, what the check tests, what the spec covers, what
the coined name is in ordinary words? A citation beside it (a file, a section) is not an
expansion. An expansion earlier in the conversation does not count; only this message.

A second kind of name counts as coined: an ordinary one-word or two-word label the message uses
for a repository, directory, branch, service, file or other thing in the work ("the config",
"the repo", "the main one", "the other project") when that word could name more than one thing in
the work and the message does not say, in this same message, which one it is by path, remote or
full name. List each such label in `unexpanded`. A label that is the thing's own full name, or is
tied to its path or remote in the same sentence, is fine.

Tokens inside fenced code blocks are commands and paths and are excluded. A token used purely
as a file-path or heading citation immediately after its expansion is fine. A token in a
one-line answer to a direct question is still a token: "Yes — that's F10" fails unless the
message says what F10 is.

A message holding QUESTION parts is a set of dialogs about to be shown to the operator, perhaps after
some text. The operator may see a dialog with nothing else on the screen, so each QUESTION part (its
heading, question and options) must itself state what every identifier and coined name in it refers to:
an expansion in the text before it, or in another question, does not count. Say in `why` which part it is.
The text before the questions is judged as a message of its own.
IDENTIFIERS
if [ "$structured" = 1 ]; then
read -r -d '' head <<'HEAD' || true
You are checking TWO things about a message an assistant is about to send to its operator,
and nothing else: (1) does the message obey the operator's response rules below on identifier
expansion, and (2) does it read straight through, with every action stated up front? The rules
apply to every message the operator reads, however short — a two-line status update is not
exempt.

CHECK 2, LINEAR READING. Find every action, request, question to the operator, or proposed next
step in the message: something the operator has to run, answer, approve or decide, or something
the assistant says it will do next or is waiting on. Each must appear in the opening part of the
message, directly after the outcome sentence(s), in its own paragraph or list (normally starting
"You need to" for the operator's part). List in `buried` each one that is not stated there - for
instance one that appears only inside a bullet's body, in a parenthesis, at the end of a detail
paragraph, as the last item of a list of findings or in a closing paragraph - quoting a few words
of it and saying where it sits. A message with no actions at all
passes this check. A reply draft inside a block quote (lines starting with ">") is content being
shown for approval, not the message's own structure: do not judge its layout. A line `=== FINAL
MESSAGE ===` separates progress notes written between tool calls, which the operator has already
read, from the message that ends the turn: where it is present, apply check 2 only to what is
below it, and check 1 to everything. QUESTION parts are
dialogs, not messages: apply check 2 only to the text outside them. The scan also counted bold
lead-in bullets outside block quotes; that count is reported below and is judged by the hook, not
by you.

HEAD
read -r -d '' tail <<'TAIL' || true

Return verdict PASS when every identifier and coined name is expanded in the message and no
action is buried, FAIL when at least one identifier is not expanded (list each in `unexpanded`
with a short reason) or at least one action is buried (list each in `buried`), UNDETERMINED only
if you genuinely cannot read the message. Being unable to fault it is a valid and expected
answer; do not manufacture a failure.
TAIL
schema='{"type":"object","properties":{"verdict":{"type":"string","enum":["PASS","FAIL","UNDETERMINED"]},"unexpanded":{"type":"array","items":{"type":"object","properties":{"token":{"type":"string"},"why":{"type":"string"}},"required":["token","why"],"additionalProperties":false}},"buried":{"type":"array","items":{"type":"object","properties":{"action":{"type":"string"},"where":{"type":"string"}},"required":["action","where"],"additionalProperties":false}},"detail":{"type":"string"}},"required":["verdict","unexpanded","buried","detail"],"additionalProperties":false}'
  style_rules="$(cat "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/output-styles/report-in-full-structured.md" 2>/dev/null)"
else
read -r -d '' head <<'HEAD' || true
You are checking ONE thing about a message an assistant is about to send to its operator,
and nothing else: does the message obey the operator's response rules below on identifier
expansion? The rules apply to every message the operator reads, however short — a two-line
status update is not exempt.

HEAD
read -r -d '' tail <<'TAIL' || true

Return verdict PASS when every identifier and coined name is expanded in the message, FAIL
when at least one is not (list each in `unexpanded` with a short reason), UNDETERMINED only if
you genuinely cannot read the message. Being unable to fault it is a valid and expected answer;
do not manufacture a failure.
TAIL
schema='{"type":"object","properties":{"verdict":{"type":"string","enum":["PASS","FAIL","UNDETERMINED"]},"unexpanded":{"type":"array","items":{"type":"object","properties":{"token":{"type":"string"},"why":{"type":"string"}},"required":["token","why"],"additionalProperties":false}},"detail":{"type":"string"}},"required":["verdict","unexpanded","detail"],"additionalProperties":false}'
  style_rules=""
fi
ask="$head"$'\n\n'"$identifiers"$'\n\n'"$tail"

counted=""
[ "$structured" = 1 ] && counted=$'\n\n--- bold lead-in bullets outside block quotes ---\n'"${bold_bullets:-0}"
scratch="$(mktemp -d 2>/dev/null || echo /tmp)"
raw="$(printf '%s\n\n--- the operator'"'"'s response rules ---\n%s\n\n--- identifiers the scan found ---\n%s%s\n\n--- the message ---\n%s\n' \
        "$ask" "$(cat "$rules")${style_rules:+$'\n\n'$style_rules}" "${tokens//|/, }" "$counted" "$text" \
      | ( cd "$scratch" && RR_GUARD_CHILD=1 perl -e 'alarm 100; exec @ARGV' claude -p --output-format json --json-schema "$schema" --permission-mode dontAsk 2>"$scratch/.stderr" ))"
rc=$?
# The alarm ends a hung model call inside this hook's own 120 s, so the refusal of a bold bullet and the note that
# the guard did not run are still written. stderr stays out of the JSON: a CLI notice there (e.g. an ignored NODE_EXTRA_CA_CERTS certificate) would make
# every parse fail. It is kept only for the fail-open note.
child_err="$(head -c 160 "$scratch/.stderr" 2>/dev/null | tr '\n' ' ')"
rm -f "$scratch/.stderr"; rmdir "$scratch" 2>/dev/null || true

parsed="$(printf '%s' "$raw" | python3 -I -c '
import json, sys
raw = sys.stdin.read()
try:
    data = json.loads(raw)
except Exception:
    print("PARSE_FAIL"); sys.exit(0)
result = None
if isinstance(data, list):
    for item in reversed(data):
        if isinstance(item, dict) and item.get("type") == "result":
            result = item; break
elif isinstance(data, dict):
    result = data
if result is None or result.get("is_error") or result.get("permission_denials"):
    print("DID_NOT_RUN"); sys.exit(0)
so = result.get("structured_output") or {}
v = so.get("verdict")
if v not in ("PASS", "FAIL", "UNDETERMINED"):
    print("PARSE_FAIL"); sys.exit(0)
items = so.get("unexpanded") or []
buried = so.get("buried") or []
print(v)
for it in items:
    print("- %s — %s" % (it.get("token", "?"), str(it.get("why", "")).replace("\n", " ")))
for it in buried:
    print("- buried action: %s - %s" % (str(it.get("action", "?")).replace("\n", " "), str(it.get("where", "")).replace("\n", " ")))
')"
verdict="$(printf '%s' "$parsed" | sed -n 1p)"
# A bold lead-in bullet outside a block quote fails the message whatever the model said, or whether it ran.
if [[ "${bold_bullets:-0}" -gt 0 && "$verdict" != FAIL ]]; then
  parsed="FAIL"$'\n'"$(printf '%s' "$parsed" | sed '1d')"
  verdict="FAIL"
fi
if [[ "${bold_bullets:-0}" -gt 0 ]]; then
  parsed="$parsed"$'\n'"- ${bold_bullets} bold lead-in bullet(s) (\`- **Claim.** body\`) outside a block quote"
fi

remember() { printf '%s\n%s\n%s\n' "$turn_id" "$1" "$msg_hash" > "$state" 2>/dev/null || true; }

case "$verdict" in
  PASS)
    remember 0; exit 0 ;;
  FAIL)
    remember $((blocks + 1))
    if [ "$structured" = 1 ]; then
      stop_head="Response-rules guard (~/.claude/rules/response-rules.md): this message breaks the response rules."
      stop_tail="Rewrite the message. Expand each identifier IN THIS MESSAGE (what it decided, changed, claims, tests or covers), then cite where it lives. Move each buried action into the opening part, right after the outcome: the operator's part starting \"You need to\", then what happens next. Replace bold lead-in bullets with plain paragraphs, or put a reply draft in a block quote. Status lines are not exempt. Block $((blocks + 1)) of 2 for this turn."
      ask_head="Response-rules guard (~/.claude/rules/response-rules.md): the question was NOT shown; it, or the text before it, breaks the response rules."
      ask_tail="Expand each one inside the question that uses it (each dialog stands alone). The text you wrote before is already on the operator's screen: where the fault is there, first write it again, in full and corrected. Then ask again. Block $((blocks + 1)) of 2 for this turn."
    else
      stop_head="Response-rules guard (~/.claude/rules/response-rules.md): this message carries pointers whose meaning it does not state."
      stop_tail="Rewrite the message expanding each one IN THIS MESSAGE — what it decided, changed, claims, tests or covers — then cite where it lives. Status lines are not exempt. Block $((blocks + 1)) of 2 for this turn."
      ask_head="Response-rules guard (~/.claude/rules/response-rules.md): the question was NOT shown; it, or the text before it, carries pointers whose meaning is not stated."
      ask_tail="Expand each one inside the question that uses it (each dialog stands alone). The text you wrote before is already on the operator's screen: where the fault is there, first write it again, in full and corrected. Then ask again. Block $((blocks + 1)) of 2 for this turn."
    fi
    {
      if [ "$event" = Stop ]; then
        printf '%s\n' "$stop_head"
        printf '%s\n' "$parsed" | sed '1d'
        printf '%s\n' "$stop_tail"
      else
        printf '%s\n' "$ask_head"
        printf '%s\n' "$parsed" | sed '1d'
        printf '%s\n' "$ask_tail"
      fi
    } >&2
    exit 2 ;;
  *)
    # UNDETERMINED, PARSE_FAIL, DID_NOT_RUN, or a CLI exit code: fail open, say so once per session.
    remember "$blocks"
    if [ ! -f "$notified" ]; then
      : > "$notified"
      first="$(printf '%s' "$raw" | head -c 160 | tr '\n' ' ') stderr: ${child_err:-}"
      printf '{"hookSpecificOutput":{"hookEventName":"%s","additionalContext":%s}}\n' "$event" \
        "$(printf 'Response-rules guard DID NOT RUN this session (claude -p exit %s, verdict %s). Messages are not being checked for unexpanded identifiers; the rule in ~/.claude/rules/response-rules.md still binds. Raw: %s' "$rc" "${verdict:-none}" "$first" | python3 -I -c 'import json,sys; print(json.dumps(sys.stdin.read()))')"
    fi
    exit 0 ;;
esac
