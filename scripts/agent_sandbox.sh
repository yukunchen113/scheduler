#!/usr/bin/env bash
# One-step hardened CLI wrapper to launch an isolated Docker Sandboxes (sbx) agent harness.
#
# Enforces S01/S03/S04/S09/S11/S24/S26/S27 fail-closed gates before starting any agent:
#   - sbx >= 0.55.0 + macOS codesign --verify --deep --strict on Sbx.app
#   - Host SSH forwarding, shared skills, browser launch, FUSE, plaintext HTTP secrets ALL disabled
#   - Network policy MUST be Locked Down (default-deny-all)
#   - Strictly mountless by default (optional --clone creates a disposable shallow copy with hooks stripped)
#   - Optional --allow HOST rules strictly validated (no wildcards/IPs/localhost) and auto-pruned on wipe
#
# Usage:
#   plex-sandbox --agent claude --name my-task --allow api.anthropic.com
#   plex-sandbox --agent shell --kit-digest docker.io/sbx/shell@sha256:... --allow-unsigned-pinned-digest
#   plex-sandbox --list
#   plex-sandbox --wipe my-task
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

SCRATCH_ROOT="/tmp/plex-sbx-work"
AGENT="claude"
NAME=""
KIT_DIGEST=""
ALLOW_UNSIGNED_PINNED=0
CLONE_SRC=""
EPHEMERAL=0
DETACH=0
ACTION="run"
WIPE_NAME=""
ALLOW_HOSTS=()

usage() {
  cat <<'EOF'
Hardened One-Step Agent Sandbox Launcher (sbx v0.55+)

Usage:
  agent_sandbox.sh [OPTIONS]

Actions:
  (default)                        Verify security posture, create/attach isolated sandbox, optionally wipe on exit
  --list                           List active sandboxes and effective network policy
  --wipe NAME                      Delete sandbox NAME, remove scratch clone, and print remaining policy rules
  --help, -h                       Show this help

Launch Options:
  --agent AGENT                    Agent shortcut: claude | codex | gemini | opencode | shell (default: claude)
  --name NAME                      Sandbox name (alphanumeric/_/-; default: plex-<agent>-<timestamp>)
  --kit-digest REF@sha256:...      Use an exact immutable OCI kit digest instead of mutable tag
  --allow-unsigned-pinned-digest   Temporarily allow an unsigned kit ONLY when --kit-digest has @sha256:<64hex>
                                   (restores kit.requireSignature=true immediately after creation)
  --clone PATH                     Create a clean disposable shallow git clone (hooks stripped) instead of mountless
  --allow HOST                     Allow outbound HTTPS to exact hostname (repeatable; no wildcards/IPs/localhost)
  --ephemeral                      Automatically wipe sandbox & remove temporary --allow rules on exit
  --detach                         Create sandbox without opening an interactive TTY session

Examples:
  # Mountless Claude sandbox with Anthropic API only, auto-wiped on exit:
  plex-sandbox --agent claude --allow api.anthropic.com --ephemeral

  # Shell sandbox pinned to an audited immutable @sha256 digest:
  plex-sandbox --agent shell \
    --kit-digest docker.io/sbx/shell@sha256:bebcacc257b4c23cef012951a169b96d59735f0f62e076ae214928a09832a204 \
    --allow-unsigned-pinned-digest --ephemeral
EOF
}

fail() { printf "[BLOCKED] %s\n" "$1" >&2; exit 1; }
info() { printf "==> %s\n" "$1"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent) AGENT="${2:?Missing value for --agent}"; shift 2 ;;
    --name) NAME="${2:?Missing value for --name}"; shift 2 ;;
    --kit-digest) KIT_DIGEST="${2:?Missing value for --kit-digest}"; shift 2 ;;
    --allow-unsigned-pinned-digest) ALLOW_UNSIGNED_PINNED=1; shift ;;
    --clone) CLONE_SRC="${2:?Missing value for --clone}"; shift 2 ;;
    --allow) ALLOW_HOSTS+=("${2:?Missing value for --allow}"); shift 2 ;;
    --ephemeral) EPHEMERAL=1; shift ;;
    --detach) DETACH=1; shift ;;
    --list) ACTION="list"; shift ;;
    --wipe) ACTION="wipe"; WIPE_NAME="${2:?Missing sandbox name for --wipe}"; shift 2 ;;
    --help|-h) usage; exit 0 ;;
    *) fail "Unknown argument: $1 (run with --help)" ;;
  esac
done

validate_name() {
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{1,62}$ ]] || fail "Invalid name '$1' (allowed: A-Za-z0-9_-)."
}

validate_allow_host() {
  local h="$1"
  [[ "$h" != *"*"* ]] || fail "Wildcards forbidden in --allow: '$h' (S26)"
  [[ "$h" != *"://"* && "$h" != *"/"* ]] || fail "Pass bare hostname only to --allow, not URL: '$h'"
  [[ "$h" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$ ]] \
    || fail "Invalid or non-FQDN hostname in --allow: '$h'"
  local lower
  lower="$(printf '%s' "$h" | tr '[:upper:]' '[:lower:]')"
  case "$lower" in
    localhost|*.local|*.internal|host.docker.internal)
      fail "Host/internal destination forbidden in --allow: '$h' (S05)" ;;
  esac
  # Reject raw IPv4 literals
  if [[ "$h" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    fail "Raw IP addresses forbidden in --allow: '$h' (S26)"
  fi
}

verify_posture() {
  command -v sbx >/dev/null 2>&1 || fail "sbx CLI not found in PATH ($HOME/.local/bin)."

  # S27: sbx version >= 0.55.0
  local ver_raw ver
  ver_raw="$(sbx version 2>&1 | head -n 1)"
  ver="$(printf '%s' "$ver_raw" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || echo '0.0.0')"
  python3 -c 'import sys; exit(0 if tuple(int(x) for x in sys.argv[1].split(".")[:3]) >= (0, 55, 0) else 1)' "$ver" \
    || fail "S27: sbx version $ver < 0.55.0. Upgrade before running agents."

  # S09: macOS code-signature verification on Sbx.app
  if [[ "$(uname -s)" == "Darwin" ]]; then
    local sbx_real app_bundle
    sbx_real="$(python3 -c 'import os, shutil; print(os.path.realpath(shutil.which("sbx")))')"
    app_bundle="${sbx_real%/Contents/MacOS/sbx}"
    if [[ "$app_bundle" == *.app ]]; then
      codesign --verify --deep --strict "$app_bundle" 2>/dev/null \
        || fail "S09: Sbx.app failed macOS codesign verification!"
    fi
  fi

  # S24 / S06 / S09: Verify locked-down daemon settings
  local pairs=(
    "ssh.agentForwardingEnabled=false"
    "skills.defaultMode=off"
    "browser.enabled=false"
    "sandbox.fuse=false"
    "secret.allowPlaintextHTTP=none"
    "kit.allowLocalKits=false"
  )
  for pair in "${pairs[@]}"; do
    local key="${pair%%=*}"
    local exp="${pair#*=}"
    local got
    got="$(sbx settings get "$key" 2>/dev/null | tr -d '\r\n' | tr '[:upper:]' '[:lower:]')"
    [[ "$got" == "$exp" ]] \
      || fail "S24/S09 posture drift: sbx setting '$key' is '$got' (expected '$exp'). Fix with: sbx settings set $key $exp"
  done

  # S26: Network policy must be default-deny-all
  local pol
  pol="$(sbx policy ls 2>&1 || true)"
  [[ "$pol" == *"default-deny-all"* ]] \
    || fail "S26: sbx network policy is NOT Locked Down (default-deny-all missing). Run: sbx policy reset"
}

if [[ "$ACTION" == "list" ]]; then
  command -v sbx >/dev/null 2>&1 || fail "sbx CLI not found."
  info "Active sandboxes"
  sbx ls
  info "Effective network & filesystem policy"
  sbx policy ls
  exit 0
fi

if [[ "$ACTION" == "wipe" ]]; then
  validate_name "$WIPE_NAME"
  info "Removing sandbox '$WIPE_NAME'"
  sbx rm -f "$WIPE_NAME" || true
  if [[ -d "${SCRATCH_ROOT}/${WIPE_NAME}" ]]; then
    info "Removing disposable scratch clone ${SCRATCH_ROOT}/${WIPE_NAME}"
    rm -rf "${SCRATCH_ROOT:?}/${WIPE_NAME}"
  fi
  info "Remaining network rules (prune any unused temporary rules with: sbx policy rm network --resource HOST)"
  sbx policy ls
  exit 0
fi

# Validate arguments before touching anything
case "$AGENT" in
  claude|codex|gemini|opencode|shell) ;;
  *) fail "Unsupported --agent '$AGENT' (allowed: claude, codex, gemini, opencode, shell)" ;;
esac

if [[ -z "$NAME" ]]; then
  NAME="plex-${AGENT}-$(date +%Y%m%d-%H%M%S)"
fi
validate_name "$NAME"

if [[ -n "$KIT_DIGEST" ]]; then
  [[ "$KIT_DIGEST" =~ ^docker\.io/sbx/[a-z0-9._-]+@sha256:[0-9a-f]{64}$ ]] \
    || fail "S09: --kit-digest must be an immutable digest under docker.io/sbx/ (e.g. docker.io/sbx/shell@sha256:<64hex>)"
fi

if [[ "$ALLOW_UNSIGNED_PINNED" -eq 1 && -z "$KIT_DIGEST" ]]; then
  fail "S09: --allow-unsigned-pinned-digest requires an explicit immutable --kit-digest REF@sha256:<64hex> (never mutable tags)."
fi

for host in "${ALLOW_HOSTS[@]+"${ALLOW_HOSTS[@]}"}"; do
  validate_allow_host "$host"
done

# Guard --clone path (never clone $HOME or /)
CLONE_DEST=""
if [[ -n "$CLONE_SRC" ]]; then
  src_real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$CLONE_SRC")"
  home_real="$(python3 -c 'import os; print(os.path.realpath(os.path.expanduser("~")))')"
  [[ -d "$src_real/.git" ]] || fail "S03: --clone source must be a git repository: $src_real"
  [[ "$src_real" != "/" && "$src_real" != "$home_real" ]] \
    || fail "S03: Refusing to clone root or HOME directory."
  mkdir -p "$SCRATCH_ROOT"
  chmod 700 "$SCRATCH_ROOT"
  CLONE_DEST="${SCRATCH_ROOT}/${NAME}"
  [[ ! -e "$CLONE_DEST" ]] || fail "Scratch directory already exists: $CLONE_DEST"
fi

# Run all fail-closed posture gates
info "Verifying sbx security posture (S09/S24/S26/S27)"
verify_posture

# Track temporary policy rules & kit.requireSignature restoration cleanly on exit
ADDED_HOSTS=()
RESTORE_KIT_SIG=0
cleanup() {
  if [[ "$RESTORE_KIT_SIG" -eq 1 ]]; then
    sbx settings set kit.requireSignature true >/dev/null 2>&1 || true
  fi
  if [[ "$EPHEMERAL" -eq 1 ]]; then
    info "Ephemeral mode: wiping sandbox '$NAME' and pruning temporary egress rules"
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

# Prepare clean disposable clone (with .git/hooks stripped so host Git hooks cannot linger)
if [[ -n "$CLONE_DEST" ]]; then
  info "Creating clean shallow disposable clone at $CLONE_DEST (no host remote/hooks)"
  git clone --depth 1 --no-hardlinks "$CLONE_SRC" "$CLONE_DEST"
  rm -rf "$CLONE_DEST/.git/hooks" "$CLONE_DEST/.env"
fi

# Apply explicitly requested egress allowlist hosts
for host in "${ALLOW_HOSTS[@]+"${ALLOW_HOSTS[@]}"}"; do
  info "Allowing outbound network host: $host"
  sbx policy allow network "$host"
  ADDED_HOSTS+=("$host")
done

# Create sandbox (strictly --skills=off, mountless unless --clone was given)
TARGET_REF="${KIT_DIGEST:-$AGENT}"
if [[ "$ALLOW_UNSIGNED_PINNED" -eq 1 ]]; then
  orig_sig="$(sbx settings get kit.requireSignature 2>/dev/null | tr -d '\r\n')"
  if [[ "$orig_sig" == "true" ]]; then
    info "Temporarily permitting exact audited digest $KIT_DIGEST (will restore kit.requireSignature=true immediately)"
    sbx settings set kit.requireSignature false >/dev/null
    RESTORE_KIT_SIG=1
  fi
fi

info "Creating isolated microVM sandbox '$NAME' (target=$TARGET_REF, skills=off, mount=${CLONE_DEST:-none})"
if [[ -n "$CLONE_DEST" ]]; then
  sbx create --name "$NAME" --skills=off "$TARGET_REF" "$CLONE_DEST"
else
  sbx create --name "$NAME" --skills=off "$TARGET_REF"
fi

if [[ "$RESTORE_KIT_SIG" -eq 1 ]]; then
  sbx settings set kit.requireSignature true >/dev/null
  RESTORE_KIT_SIG=0
  info "Restored kit.requireSignature=true"
fi

if [[ "$DETACH" -eq 1 ]]; then
  info "Sandbox '$NAME' created (detached). Attach with: sbx run --name $NAME"
else
  info "Launching sandbox '$NAME' (exit to return; use --wipe $NAME later if not --ephemeral)"
  sbx run --name "$NAME"
fi

if [[ "$EPHEMERAL" -eq 0 ]]; then
  echo ""
  echo "Sandbox '$NAME' is stopped (guest state persists until wiped)."
  if [[ -n "$CLONE_DEST" ]]; then
    echo "Review diffs BEFORE copying anything back to your real repo (R10/S25):"
    echo "  git -C '$CLONE_DEST' status && git -C '$CLONE_DEST' diff"
  fi
  echo "When finished, wipe cleanly:"
  echo "  $0 --wipe $NAME"
fi
