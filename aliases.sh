# Token Guard shortcuts; source this file from interactive Bash.
# Functions support arguments and preserve the current working directory.
token-guard() {
  local root="$HOME/projects/token-guard" py=python3
  [ -x "$root/.venv/bin/python" ] && py="$root/.venv/bin/python"
  "$py" "$root/planner.py" "$@"
}
ai() { token-guard run "$@"; }
ai-est() { token-guard run --estimate-only "$@"; }
gpt-fast() { token-guard run --profile gpt-fast "$@"; }
gpt-mid() { token-guard run --profile gpt-mid "$@"; }
gpt-high() { token-guard run --profile gpt-high "$@"; }
gpt-max() { token-guard run --profile gpt-max "$@"; }
claude-fast() { token-guard run --profile claude-fast "$@"; }
claude-mid() { token-guard run --profile claude-mid "$@"; }
claude-high() { token-guard run --profile claude-high "$@"; }
claude-max() { token-guard run --profile claude-max "$@"; }
