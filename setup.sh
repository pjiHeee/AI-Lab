#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
command -v uv >/dev/null || { echo "uv is required"; exit 1; }
if [[ -e .venv/Scripts ]]; then echo "Windows .venv detected; move it aside first."; exit 1; fi
if [[ ! -x .venv/bin/python ]]; then uv venv --python 3.12 .venv; fi
uv pip install --python .venv/bin/python -r requirements.txt
[[ -e .env ]] || cp .env.example .env
echo "Setup complete. Run bash start.sh"
