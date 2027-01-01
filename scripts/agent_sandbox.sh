#!/usr/bin/env bash
# One-step hardened CLI to launch an isolated Docker Sandboxes (sbx) agent harness.
#
# Examples:
#   plex-sandbox claude                   # Mountless Claude + api.anthropic.com only, auto-wiped on exit
#   plex-sandbox claude .                 # Same, with a disposable shallow clone of current repo (hooks stripped)
#   plex-sandbox codex                    # Mountless Codex + api.openai.com only, auto-wiped on exit
#   plex-sandbox shell                    # Mountless offline shell microVM, auto-wiped on exit
#   plex-sandbox ls                       # List sandboxes & effective policy
#   plex-sandbox wipe <name>              # Wipe a kept sandbox
#
# Security enforced automatically on every run (fail-closed):
#   - sbx >= 0.55.0 + macOS codesign --verify --deep --strict on Sbx.app (S09/S27)
#   - SSH forwarding, shared skills, host browser, FUSE, plaintext HTTP secrets, local kits OFF (S24/S06/S09)
#   - Locked Down default-deny network policy required; exact-digest @sha256 kits only (never :latest)
#   - Auto-wipes microVM, scratch clone, and temporary allow rules on exit (unless --keep is passed)
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

SCRATCH_ROOT="/tmp/plex-sbx-work"

# Audited immutable OCI kit digests (S09: never resolve mutable :latest tags)
pinned_kit_for() {
  case "$1" in
    shell)    echo "docker.io/sbx/shell@sha256:bebcacc257b4c23cef012951a169b96d59735f0f62e076ae214928a09832a204" ;;
    claude)   echo "docker.io/sbx/claude@sha256:4a7249ba9e432fcf38d0cddb03c825766cb6143bfd9660a7accd9854b32bd10e" ;;
    codex)    echo "docker.io/sbx/codex@sha256:7c6c666bb9308d96236ab9831f9929db06d2b11a1fe4fdab85c4b6db73c0fef7" ;;
    opencode) echo "docker.io/sbx/opencode@sha256:16dfb2286bf4395c5ba8539240caca6f5e17fab12100c326eb7c0bac6338480e" ;;
    *) return 1 ;;
  esac
}

default_allow_for() {
  case "$1" in
    claude) echo "api.anthropic.com" ;;
    codex)  echo "api.openai.com" ;;
    *)      echo "" ;;
  esac
}

usage() {
  cat <<'EOF'
plex-sandbox — One-step hardened agent microVM launcher

Usage:
  plex-sandbox <claude|codex|opencode|shell> [REPO_PATH] [OPTIONS]
  plex-sandbox ls
  plex-sandbox wipe <NAME>

Options:
  --allow HOST    Allow an extra outbound HTTPS hostname (repeatable; no wildcards/IPs/localhost)
  --keep          Keep sandbox & scratch clone after exiting (default: auto-wipe on exit)
  --name NAME     Custom sandbox name
  --detach        Create sandbox without attaching TTY
  --help, -h      Show this help
EOF
}

fail() { printf "[BLOCKED] %s\n" "$1" >&2; exit 1; }
info() { printf "==> %s\n" "$1"; }

validate_name() {
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{1,62}$ ]] || fail "Invalid name '$1' (allowed: A-Za-z0-9_-)."
}

validate_allow_host() {
  local h="$1"
  [[ "$h" != *"*"* ]] || fail "Wildcards forbidden in --allow: '$h' (S26)"
  [[ "$h" != *"://"* && "$h" != *"/"* ]] || fail "Pass bare hostname only to --allow: '$h'"
  [[ "$h" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$ ]] \
    || fail "Invalid FQDN hostname in --allow: '$h'"
  local lower
  lower="$(printf '%s' "$h" | tr '[:upper:]' '[:lower:]')"
  case "$lower" in
    localhost|*.local|*.internal|host.docker.internal)
      fail "Host/internal destination forbidden in --allow: '$h' (S05)" ;;
  esac
  [[ ! "$h" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Raw IP forbidden in --allow: '$h' (S26)"
}

verify_posture() {
  command -v sbx >/dev/null 2>&1 || fail "sbx CLI not found in PATH ($HOME/.local/bin)."

  local ver_raw ver
  ver_raw="$(sbx version 2>&1 | head -n 1)"
  ver="$(printf '%s' "$ver_raw" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || echo '0.0.0')"
  python3 -c 'import sys; exit(0 if tuple(int(x) for x in sys.argv[1].split(".")[:3]) >= (0, 55, 0) else 1)' "$ver" \
    || fail "S27: sbx version $ver < 0.55.0."

  if [[ "$(uname -s)" == "Darwin" ]]; then
    local sbx_real app_bundle
    sbx_real="$(python3 -c 'import os, shutil; print(os.path.realpath(shutil.which("sbx")))')"
    app_bundle="${sbx_real%/Contents/MacOS/sbx}"
    if [[ "$app_bundle" == *.app ]]; then
      codesign --verify --deep --strict "$app_bundle" 2>/dev/null \
        || fail "S09: Sbx.app failed macOS codesign verification!"
    fi
  fi

  local pairs=(
    "ssh.agentForwardingEnabled=false"
    "skills.defaultMode=off"
    "browser.enabled=false"
    "sandbox.fuse=false"
    "secret.allowPlaintextHTTP=none"
    "kit.allowLocalKits=false"
  )
  for pair in "${pairs[@]}"; do
    local key="${pair%%=*}" exp="${pair#*=}" got
    got="$(sbx settings get "$key" 2>/dev/null | tr -d '\r\n' | tr '[:upper:]' '[:lower:]')"
    [[ "$got" == "$exp" ]] || fail "S24/S09 drift: '$key' is '$got' (expected '$exp'). Fix: sbx settings set $key $exp"
  done

  local pol
  pol="$(sbx policy ls 2>&1 || true)"
  [[ "$pol" == *"default-deny-all"* ]] || fail "S26: sbx network policy is NOT Locked Down (default-deny-all missing)."
}

[[ $# -gt 0 ]] || { usage; exit 0; }

case "$1" in
  --help|-h) usage; exit 0 ;;
  ls|--list)
    command -v sbx >/dev/null 2>&1 || fail "sbx CLI not found."
    sbx ls
    sbx policy ls
    exit 0
    ;;
  wipe|--wipe)
    WIPE_NAME="${2:?Usage: plex-sandbox wipe <NAME>}"
    validate_name "$WIPE_NAME"
    sbx rm -f "$WIPE_NAME" || true
    [[ -d "${SCRATCH_ROOT}/${WIPE_NAME}" ]] && rm -rf "${SCRATCH_ROOT:?}/${WIPE_NAME}"
    sbx policy ls
    exit 0
    ;;
esac

AGENT="$1"
shift
KIT_DIGEST="$(pinned_kit_for "$AGENT" || true)"
[[ -n "$KIT_DIGEST" ]] || fail "Unknown agent '$AGENT' (use: claude, codex, opencode, shell, ls, wipe)"

CLONE_SRC=""
KEEP=0
DETACH=0
NAME=""
ALLOW_HOSTS=()

# Optional positional repo path (creates a clean disposable shallow clone, NEVER mounts live repo)
if [[ $# -gt 0 && "$1" != --* ]]; then
  CLONE_SRC="$1"
  shift
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --allow)  ALLOW_HOSTS+=("${2:?Missing hostname for --allow}"); shift 2 ;;
    --keep)   KEEP=1; shift ;;
    --name)   NAME="${2:?Missing value for --name}"; shift 2 ;;
    --detach) DETACH=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) fail "Unknown option: $1 (run: plex-sandbox --help)" ;;
  esac
done

[[ -n "$NAME" ]] || NAME="plex-${AGENT}-$(date +%Y%m%d-%H%M%S)"
validate_name "$NAME"

default_host="$(default_allow_for "$AGENT")"
[[ -n "$default_host" ]] && ALLOW_HOSTS=("$default_host" "${ALLOW_HOSTS[@]+"${ALLOW_HOSTS[@]}"}")

for h in "${ALLOW_HOSTS[@]+"${ALLOW_HOSTS[@]}"}"; do
  validate_allow_host "$h"
done

CLONE_DEST=""
if [[ -n "$CLONE_SRC" ]]; then
  src_real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$CLONE_SRC")"
  home_real="$(python3 -c 'import os; print(os.path.realpath(os.path.expanduser("~")))')"
  [[ -d "$src_real/.git" ]] || fail "S03: repo path must be a git repository: $src_real"
  [[ "$src_real" != "/" && "$src_real" != "$home_real" ]] || fail "S03: refusing to clone / or HOME."
  mkdir -p "$SCRATCH_ROOT" && chmod 700 "$SCRATCH_ROOT"
  CLONE_DEST="${SCRATCH_ROOT}/${NAME}"
  [[ ! -e "$CLONE_DEST" ]] || fail "Scratch directory already exists: $CLONE_DEST"
fi

info "Checking sbx posture (S09/S24/S26/S27)"
verify_posture

ADDED_HOSTS=()
RESTORE_KIT_SIG=0
cleanup() {
  if [[ "$RESTORE_KIT_SIG" -eq 1 ]]; then
    sbx settings set kit.requireSignature true >/dev/null 2>&1 || true
  fi
  if [[ "$KEEP" -eq 0 ]]; then
    info "Auto-wiping '$NAME' and pruning temporary allow rules"
    sbx rm -f "$NAME" >/dev/null 2>&1 || true
    for h in "${ADDED_HOSTS[@]+"${ADDED_HOSTS[@]}"}"; do
      sbx policy rm network --resource "$h" >/dev/null 2>&1 || true
    done
    if [[ -n "$CLONE_DEST" && -d "$CLONE_DEST" ]]; then
      rm -rf "$CLONE_DEST"
    fi
  fi
}
trap cleanup EXIT

if [[ -n "$CLONE_DEST" ]]; then
  info "Cloning disposable shallow copy to $CLONE_DEST (hooks & .env stripped)"
  git clone --depth 1 --no-hardlinks "$CLONE_SRC" "$CLONE_DEST"
  rm -rf "$CLONE_DEST/.git/hooks" "$CLONE_DEST/.env"
fi

for h in "${ALLOW_HOSTS[@]+"${ALLOW_HOSTS[@]}"}"; do
  sbx policy allow network "$h" >/dev/null
  ADDED_HOSTS+=("$h")
done

# Upstream docker.io/sbx/* kits are currently unsigned; permit ONLY our exact pinned @sha256 digest during create
if [[ "$(sbx settings get kit.requireSignature 2>/dev/null | tr -d '\r\n')" == "true" ]]; then
  sbx settings set kit.requireSignature false >/dev/null
  RESTORE_KIT_SIG=1
fi

info "Starting '$NAME' ($AGENT, mount=${CLONE_DEST:-none}, allow=${ALLOW_HOSTS[*]:-none})"
if [[ -n "$CLONE_DEST" ]]; then
  sbx create --name "$NAME" --skills=off "$KIT_DIGEST" "$CLONE_DEST" >/dev/null
else
  sbx create --name "$NAME" --skills=off "$KIT_DIGEST" >/dev/null
fi

if [[ "$RESTORE_KIT_SIG" -eq 1 ]]; then
  sbx settings set kit.requireSignature true >/dev/null
  RESTORE_KIT_SIG=0
fi

if [[ "$DETACH" -eq 1 ]]; then
  info "Ready (detached): sbx run --name $NAME"
else
  sbx run --name "$NAME"
fi

if [[ "$KEEP" -eq 1 ]]; then
  echo ""
  [[ -n "$CLONE_DEST" ]] && echo "Review diffs before copying back: git -C '$CLONE_DEST' diff"
  echo "Wipe when done: plex-sandbox wipe $NAME"
fi
