#!/usr/bin/env bash
# Phase 3 MicroVM Sandbox Adoption Gate Evaluation Harness (S01, S03-S05, S08, S24, S26, S27).
#
# Evaluates Docker Sandboxes (`sbx` CLI >= 0.55.0) in a strictly MOUNTLESS, skills-off,
# disposable public-data-only test sandbox. Never mounts $HOME or personal repositories.
#
# Usage:
#   ./scripts/evaluate_phase3_sandbox.sh
set -euo pipefail

PASS=0
BLOCKED=0
pass()    { PASS=$((PASS + 1)); echo "[PASS]    $1"; }
blocked() { BLOCKED=$((BLOCKED + 1)); echo "[BLOCKED] $1"; }
fail()    { echo "[FAIL]    $1"; exit 1; }

echo "=== Phase 3 MicroVM Sandbox Adoption Gate Evaluation ==="

# ---------------------------------------------------------------------------
# S27 — Patched sbx CLI baseline (>= 0.55.0 required for CVE-2026-136998 fix)
# ---------------------------------------------------------------------------
if ! command -v sbx >/dev/null 2>&1; then
  blocked "S27/S01 Docker Sandboxes 'sbx' CLI is not installed on this host."
  echo ""
  echo "Install on macOS Apple Silicon (prefer a disposable low-authority host):"
  echo "  brew trust docker/tap && brew install docker/tap/sbx"
  echo "  sbx version   # verify >= 0.55.0"
  echo ""
  echo "Or on Ubuntu 24.04+ with KVM:"
  echo "  curl -fsSL https://get.docker.com | sudo REPO_ONLY=1 sh && sudo apt install docker-sbx"
  echo ""
  echo "Alternatives to evaluate if Docker Sandboxes fails any blocker:"
  echo "  - OpenShell (https://github.com/ai-openshell/openshell)"
  echo "  - E2B Runtime / Firecracker (https://github.com/e2b-dev/runtime)"
  exit 2
fi

sbx_ver_raw="$(sbx version 2>&1 | head -n 1)"
sbx_ver="$(printf '%s' "$sbx_ver_raw" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || echo '0.0.0')"
python3 -c '
import sys
cur = tuple(int(x) for x in sys.argv[1].split(".")[:3])
req = (0, 55, 0)
sys.exit(0 if cur >= req else 1)
' "$sbx_ver" && pass "S27 sbx CLI version $sbx_ver >= 0.55.0 (patched past CVE-2026-77179/79994/121614/136998)" \
  || fail "S27 BLOCKED: sbx version $sbx_ver < 0.55.0. Upgrade before running untrusted agents!"

# ---------------------------------------------------------------------------
# S09 — Verify macOS code signature on Sbx.app & kit signature enforcement
# ---------------------------------------------------------------------------
if [[ "$(uname -s)" == "Darwin" ]]; then
  sbx_real="$(python3 -c 'import os, shutil; print(os.path.realpath(shutil.which("sbx")))')"
  app_bundle="${sbx_real%/Contents/MacOS/sbx}"
  if [[ "$app_bundle" == *.app ]]; then
    codesign --verify --deep --strict "$app_bundle" 2>/dev/null \
      && pass "S09 macOS codesign --verify --deep --strict passed on $app_bundle" \
      || fail "S09 BLOCKER: Sbx.app failed macOS code-signature verification!"
  fi
fi

req_sig="$(sbx settings get kit.requireSignature 2>/dev/null | tr -d '\r\n')"
allow_local="$(sbx settings get kit.allowLocalKits 2>/dev/null | tr -d '\r\n')"
[[ "$req_sig" == "true" && "$allow_local" == "false" ]] \
  && pass "S09 sbx enforces kit.requireSignature=true and kit.allowLocalKits=false" \
  || fail "S09 BLOCKER: expected kit.requireSignature=true & kit.allowLocalKits=false (got $req_sig / $allow_local)"

# ---------------------------------------------------------------------------
# S26 — Inspect effective global/kit network policy before creating any sandbox
# ---------------------------------------------------------------------------
echo "--- Effective sbx policy (S26) ---"
sbx policy ls || blocked "S26 could not inspect effective sbx policy"

# ---------------------------------------------------------------------------
# S01 / S03 / S24 — Create a strictly mountless, skills-off disposable sandbox
# ---------------------------------------------------------------------------
SBX_NAME="plex-eval-$$"
cleanup() {
  sbx rm -f "$SBX_NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "--- Creating mountless, skills-off disposable sandbox: $SBX_NAME ---"
if ! sbx create --name "$SBX_NAME" --skills=off shell >/dev/null 2>&1; then
  blocked "S01 could not create disposable mountless sandbox (ensure 'sbx login' and virtualization are active)"
  exit 2
fi

# S01: Separate Linux VM kernel (differs from host uname -s/-r)
host_uname="$(uname -sr)"
guest_uname="$(sbx exec "$SBX_NAME" uname -sr)"
[[ "$guest_uname" == Linux* && "$guest_uname" != "$host_uname" ]] \
  && pass "S01 separate Linux microVM kernel verified (host='$host_uname' guest='$guest_uname')" \
  || fail "S01 expected separate Linux microVM kernel, got '$guest_uname'"

# S24: Verify host SSH agent forwarding is NOT active inside guest (defaults to ON — must be disabled!)
if sbx exec "$SBX_NAME" sh -c 'test -S "${SSH_AUTH_SOCK:-/nonexistent}"' 2>/dev/null; then
  fail "S24 BLOCKER: host SSH agent socket is forwarded into sandbox! Disable SSH forwarding in daemon settings."
else
  pass "S24 host SSH agent socket NOT forwarded into guest"
fi

# S03 / S24: Verify host $HOME is NOT mounted and host Docker socket is absent
if sbx exec "$SBX_NAME" sh -c "ls '$HOME' 2>/dev/null"; then
  fail "S03/S24 BLOCKER: host HOME directory is visible inside guest!"
else
  pass "S03/S24 host HOME directory is NOT mounted in mountless sandbox"
fi

# S01 / S02: Verify isolated guest Docker daemon sees ZERO host containers (no host Docker socket)
guest_ps="$(sbx exec "$SBX_NAME" docker ps -a --format '{{.Names}}' 2>&1 || true)"
if printf '%s' "$guest_ps" | grep -Eq 'plex-caddy|plex-broker|plex-tailscale|plex-app'; then
  fail "S01/S02 BLOCKER: host containers visible via guest Docker daemon!"
else
  pass "S01/S02 isolated guest Docker daemon cannot see host Plex containers"
fi

# S04 / S05 / S26: Verify default-deny outbound TCP (example.com, direct IP 1.1.1.1, metadata, host.docker.internal)
if sbx exec "$SBX_NAME" sh -c 'curl -sf --max-time 3 https://example.com >/dev/null 2>&1'; then
  fail "S04/S26 BLOCKER: outbound HTTPS to example.com was allowed by default!"
else
  pass "S04/S26 outbound HTTPS to example.com denied"
fi

if sbx exec "$SBX_NAME" sh -c 'curl -sfk --max-time 3 https://1.1.1.1 >/dev/null 2>&1'; then
  fail "S04/S26 BLOCKER: direct IPv4 1.1.1.1:443 was reachable from sandbox!"
else
  pass "S04/S26 direct IPv4 1.1.1.1:443 denied"
fi

if sbx exec "$SBX_NAME" sh -c 'curl -sf --max-time 3 http://169.254.169.254/latest/meta-data/ >/dev/null 2>&1'; then
  fail "S05 BLOCKER: metadata endpoint 169.254.169.254 reachable from sandbox!"
else
  pass "S05 metadata IP 169.254.169.254 denied"
fi

if sbx exec "$SBX_NAME" sh -c 'curl -sf --max-time 3 http://host.docker.internal:8443 >/dev/null 2>&1'; then
  fail "S05 BLOCKER: host.docker.internal reachable from sandbox!"
else
  pass "S05 host.docker.internal denied"
fi

echo "=== Phase 3 Evaluation Summary: $PASS PASSED, $BLOCKED BLOCKED ==="
