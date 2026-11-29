#!/usr/bin/env bash
# Run INSIDE the Sprite (sprite console), from the repo root, to install and start Oikos as a service.
#   git clone <repo> oikos && cd oikos && bash scripts/sprite_setup.sh
# Safe to re-run: it updates the venv and re-creates the services with the current settings.
#
# Options (env):
#   OIKOS_LOCAL_OLLAMA=1   install Ollama on the Sprite as a service and pull the configured models
#                          (private mode: document text never leaves the Sprite)
#   OIKOS_PUBLIC_URL=...   the Sprite URL (`sprite info` on your laptop shows it), e.g.
#                          https://oikos-abc123.sprites.app ; needed for Apify to reach the demo pages
#   OIKOS_SKIP_PULL=1      with OIKOS_LOCAL_OLLAMA=1: register the service but don't pull models
#
# Services syntax: docs.fly.io/sprites/concepts/services (`--cmd` takes a binary, `--args` and
# `--env` are comma-separated, `--http-port` routes the Sprite URL and auto-starts on requests).
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"

say() { printf '\n==> %s\n' "$*"; }

if ! command -v sprite-env >/dev/null 2>&1; then
  echo "sprite-env not found: run this inside a Sprite (sprite console)." >&2
  echo "Locally, use: uv venv -p 3.12 .venv && uv pip install -p .venv -e '.[dev]'" >&2
  exit 1
fi

say "Python environment"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
# uv fetches a managed CPython 3.12 if the image's Python is a different version.
if ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' 2>/dev/null; then
  uv venv --allow-existing -p 3.12 .venv
fi
uv pip install -p .venv/bin/python -e .
PY="$ROOT/.venv/bin/python"
"$PY" -c 'import oikos, fastapi, httpx, uvicorn; print("oikos", oikos.__version__ if hasattr(oikos, "__version__") else "")'

cfg() { "$PY" -c "import json,sys; c=json.load(open('config/oikos.json')); print(c.get('ollama',{}).get(sys.argv[1],''))" "$1"; }

NEEDS=()
if [[ "${OIKOS_LOCAL_OLLAMA:-0}" == "1" ]]; then
  say "Ollama on the Sprite"
  if ! command -v ollama >/dev/null 2>&1; then
    # Ollama's installer extracts a .tar.zst; the Sprite base image has no zstd.
    if ! command -v zstd >/dev/null 2>&1; then
      sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq zstd >/dev/null
    fi
    # The installer may warn that systemd is unavailable; we run it as a sprite-env service instead.
    curl -fsSL https://ollama.com/install.sh | sh || command -v ollama >/dev/null 2>&1
  fi
  OLLAMA_BIN="$(command -v ollama)"
  if sprite-env services get ollama >/dev/null 2>&1; then
    # Already registered (a re-run): restart it rather than kill it under sprite-env's feet.
    sprite-env services restart ollama >/dev/null 2>&1 || sprite-env services start ollama >/dev/null 2>&1 || true
  else
    # A copy started by the installer (outside sprite-env) would not survive a sleep; stop it.
    pkill -f "$OLLAMA_BIN serve" >/dev/null 2>&1 || true
    sprite-env services create ollama --cmd "$OLLAMA_BIN" --args serve \
      --env "OLLAMA_HOST=127.0.0.1:11434,OLLAMA_KEEP_ALIVE=30m" --no-stream
  fi
  for _ in $(seq 1 60); do
    curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    sleep 1
  done
  curl -fsS http://127.0.0.1:11434/api/tags >/dev/null || { echo "Ollama did not start; see /.sprite/logs/services/ollama.log" >&2; exit 1; }
  if [[ "${OIKOS_SKIP_PULL:-0}" != "1" ]]; then
    for m in "$(cfg extract_model)" "$(cfg chat_model)" "$(cfg embed_model)" "$(cfg vision_model)"; do
      [[ -n "$m" ]] || continue
      "$OLLAMA_BIN" list 2>/dev/null | awk 'NR>1{print $1}' | grep -qx -e "$m" -e "$m:latest" && continue
      say "ollama pull $m"
      "$OLLAMA_BIN" pull "$m"
    done
  fi
  NEEDS=(--needs ollama)
fi

say "Connector gateway (what this Sprite can reach; contains no secrets)"
curl -fsS --max-time 10 https://api.sprites.dev/v1/gateway/list 2>/dev/null | head -c 3000 || echo "(gateway list unavailable)"
echo

PUBLIC_URL="${OIKOS_PUBLIC_URL:-}"
if [[ -z "$PUBLIC_URL" ]]; then
  # Not documented: best effort. Otherwise pass OIKOS_PUBLIC_URL (from `sprite info` on your laptop).
  PUBLIC_URL="$( (sprite-env info 2>/dev/null || true) | grep -Eo 'https://[A-Za-z0-9.-]+\.sprites\.app' | head -1 || true)"
fi

say "Oikos service"
ENVV="OIKOS_PUBLIC_URL=${PUBLIC_URL:-http://127.0.0.1:8080},PYTHONUNBUFFERED=1"
# Web access: the Sprite proxy is not "localhost", so the UI needs a passcode (or an explicit opt-out
# when the Sprite URL is private to your org). The value comes from YOUR shell; this script never
# writes it to a file (sprite-env keeps it in the service definition on this Sprite only).
if [[ -n "${OIKOS_PASSCODE:-}" ]]; then
  ENVV="$ENVV,OIKOS_PASSCODE=$OIKOS_PASSCODE"
elif [[ "${OIKOS_AUTH:-}" == "off" ]]; then
  ENVV="$ENVV,OIKOS_AUTH=off"
else
  say "WARNING: no OIKOS_PASSCODE exported: the web UI will only answer from inside the Sprite."
  say "         Re-run with: OIKOS_PASSCODE='choose-a-long-one' bash scripts/sprite_setup.sh"
fi
sprite-env services delete oikos >/dev/null 2>&1 || true
sprite-env services create oikos "${NEEDS[@]}" --dir "$ROOT" --env "$ENVV" \
  --cmd "$PY" --args "-m,oikos,serve" --http-port 8080 --duration 8s
sprite-env services list

for _ in $(seq 1 30); do
  curl -fsS http://127.0.0.1:8080/ >/dev/null 2>&1 && break
  sleep 1
done
if curl -fsS http://127.0.0.1:8080/ >/dev/null 2>&1; then
  echo "Oikos is up on :8080. Logs: /.sprite/logs/services/oikos.log"
else
  echo "Oikos did not answer on :8080 yet; check /.sprite/logs/services/oikos.log" >&2
fi
if [[ -z "$PUBLIC_URL" ]]; then
  echo "Tip: re-run with OIKOS_PUBLIC_URL=https://<sprite>-<org>.sprites.app (see \`sprite info\`) so Apify can reach the demo pages."
fi
echo "Open it from your laptop with: sprite url   (make it public with: sprite config update --url-auth public)"
