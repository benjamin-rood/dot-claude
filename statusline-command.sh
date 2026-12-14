#!/bin/bash
# Claude Code status line, styled after the robbyrussell (oh-my-zsh) prompt:
# a bold-green arrow, cyan dir, blue "git:(...)" branch segment with a red
# branch name and a yellow dirty marker, followed by bracketed
# [ctx: N%] [model: NAME] [effort: LEVEL] segments in the same bold/normal
# palette (no dimming, to match).

input=$(cat)

cwd=$(echo "$input" | jq -r '.workspace.current_dir // .cwd')
model=$(echo "$input" | jq -r '.model.display_name')
effort=$(echo "$input" | jq -r '.effort.level // empty')
used=$(echo "$input" | jq -r '.context_window.used_percentage // empty')

dir_display=$(basename "$cwd")

branch=""
dirty=""
if git -C "$cwd" --no-optional-locks rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  branch=$(git -C "$cwd" --no-optional-locks branch --show-current 2>/dev/null)
  if [ -n "$(git -C "$cwd" --no-optional-locks status --porcelain 2>/dev/null)" ]; then
    dirty="1"
  fi
fi

BOLD_GREEN='\033[1;32m'
CYAN='\033[0;36m'
BOLD_BLUE='\033[1;34m'
BLUE='\033[0;34m'
RED='\033[0;31m'
YELLOW='\033[0;33m'
BOLD_WHITE='\033[1;37m'
RESET='\033[0m'

# ➜ <dir>
out=$(printf "${BOLD_GREEN}➜${RESET}  ${CYAN}%s${RESET}" "$dir_display")

# git:(branch) [✗]
if [ -n "$branch" ]; then
  git_seg=$(printf "${BOLD_BLUE}git:(${RED}%s" "$branch")
  if [ -n "$dirty" ]; then
    git_seg="${git_seg}$(printf "${BLUE}) ${YELLOW}✗${RESET}")"
  else
    git_seg="${git_seg}$(printf "${BLUE})${RESET}")"
  fi
  out="${out} ${git_seg}"
fi

# [ctx: NN%]
if [ -n "$used" ]; then
  out="${out} $(printf "${YELLOW}[ctx: %.0f%%]${RESET}" "$used")"
fi

# [model: NAME]
if [ -n "$model" ] && [ "$model" != "null" ]; then
  out="${out} $(printf "${BOLD_WHITE}[model: %s]${RESET}" "$model")"
fi

# [effort: LEVEL]
if [ -n "$effort" ]; then
  out="${out} $(printf "${CYAN}[effort: %s]${RESET}" "$effort")"
fi

# second line: [handoff: PATH, SIZE, HH:MM] when a handoff file exists for this session
# (its own line, so a narrow pane cuts the path, not the other segments)
sid=$(echo "$input" | jq -r '.session_id // empty')
hf="$HOME/.claude/handoffs/$sid.md"
handoff=""
if [ -n "$sid" ] && [ -f "$hf" ]; then
  handoff=$(printf "${BOLD_GREEN}[handoff: ~/.claude/handoffs/%s.md, %s, %s]${RESET}" "$sid" "$(du -h "$hf" | cut -f1)" "$(date -r "$hf" +%H:%M)")
fi

printf "%s\n" "$out"
if [ -n "$handoff" ]; then
  printf "%s\n" "$handoff"
fi
exit 0  # a missing handoff file is not a failure; a non-zero exit hides the whole status line
