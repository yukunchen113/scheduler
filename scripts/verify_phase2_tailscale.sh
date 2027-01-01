#!/usr/bin/env bash
# Phase 2 Tailscale Serve Security Gate Verification (S12-S18, S27, S29-S30).
set -euo pipefail

SECRETS_DIR="${1:-$HOME/.config/plex/server-secrets}"
CONTROL_DIR="${2:-$HOME/.config/plex/control}"
TS_HOST="${PLEX_TAILSCALE_HOST:-}"
OWNER_EMAIL="${PLEX_OWNER_EMAIL:-yukunchen113@gmail.com}"

pass() { echo "[PASS] $1"; }
fail() { echo "[FAIL] $1"; exit 1; }

echo "=== Phase 2 Tailscale Serve Security Gate Verification ==="

# ---------------------------------------------------------------------------
# S27 — Host Docker Desktop patched baseline gate (fail closed if < 4.97.0)
# ---------------------------------------------------------------------------
if [[ -f "/Applications/Docker.app/Contents/Info.plist" ]]; then
  dd_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' /Applications/Docker.app/Contents/Info.plist 2>/dev/null || echo '0.0.0')"
  python3 -c '
import sys
cur = tuple(int(x) for x in sys.argv[1].split(".")[:3])
req = (4, 97, 0)
sys.exit(0 if cur >= req else 1)
' "$dd_ver" && pass "S27 Docker Desktop $dd_ver >= 4.97.0" || fail "S27 BLOCKED: Docker Desktop is $dd_ver (< 4.97.0). Upgrade before exposing remotely!"
fi

# ---------------------------------------------------------------------------
# S09 / S27 — Tailscale image digest-pinned and version >= 1.102.3
# ---------------------------------------------------------------------------
ts_img="$(docker inspect plan_and_execute-plex-tailscale-1 --format '{{.Config.Image}}')"
[[ "$ts_img" == *"@sha256:"* ]] && pass "S09 plex-tailscale image pinned by @sha256 digest" || fail "S09 unpinned tailscale image: $ts_img"

ts_ver="$(docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale tailscale version | head -n 1 | tr -d '\r')"
python3 -c '
import sys
cur = tuple(int(x) for x in sys.argv[1].split("-")[0].split(".")[:3])
req = (1, 102, 3)
sys.exit(0 if cur >= req else 1)
' "$ts_ver" && pass "S27 Tailscale version $ts_ver >= 1.102.3" || fail "S27 Tailscale version $ts_ver < 1.102.3"

# ---------------------------------------------------------------------------
# S14 / S29 — Zero host ports published on plex-caddy; isolated caddy_ingress
# ---------------------------------------------------------------------------
caddy_ports="$(docker inspect plan_and_execute-plex-caddy-1 --format '{{json .NetworkSettings.Ports}}')"
if printf '%s' "$caddy_ports" | grep -q 'HostPort'; then
  fail "S14/S29 plex-caddy still publishes host ports in Phase 2: $caddy_ports"
else
  pass "S14/S29 plex-caddy publishes ZERO host ports (only reachable via plex-tailscale)"
fi

# ---------------------------------------------------------------------------
# S18 / S19 — Zero Funnel listeners enabled in actual Tailscale Serve status
# ---------------------------------------------------------------------------
serve_json="$(docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale tailscale serve status --json)"
printf '%s' "$serve_json" | python3 -c '
import json, sys
data = json.load(sys.stdin)
funnel = data.get("AllowFunnel") or {}
enabled = [k for k, v in funnel.items() if v]
if enabled:
    print("Funnel enabled on:", enabled)
    sys.exit(1)
sys.exit(0)
' && pass "S18/S19 Tailscale Serve status confirms ZERO Funnel public listeners" || fail "S18/S19 Funnel is enabled!"

# ---------------------------------------------------------------------------
# S15 / S29 — Proxy-auth audience allowlist + HTTPS Secure cookies enabled
# ---------------------------------------------------------------------------
app_env="$(docker inspect plan_and_execute-plex-app-1 --format '{{json .Config.Env}}')"
printf '%s' "$app_env" | grep -q '"PLEX_REQUIRE_HTTPS=1"' && pass "S29 plex-app enforces PLEX_REQUIRE_HTTPS=1 (Secure cookies)" || fail "S29 PLEX_REQUIRE_HTTPS != 1"
printf '%s' "$app_env" | grep -q '"PLEX_TRUST_PROXY_USER=1"' && pass "S15 plex-app enforces proxy user verification" || fail "S15 PLEX_TRUST_PROXY_USER != 1"

# Negative & positive tests on plex-tailscale -> plex-caddy (isolated internal caddy_ingress)
ADMIN_TOKEN="$(tr -d '\r\n' < "$SECRETS_DIR/admin_token")"
status_from_ts() {
  local extra_args="$1"
  local url="$2"
  docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale sh -c "
    wget -S -O /dev/null ${extra_args} '${url}' 2>&1 \
      | awk '{for(i=1;i<=NF;i++) if(\$i ~ /^HTTP\\//){code=\$(i+1)}} END{print code}'
  "
}

c1="$(status_from_ts "--header='Host: ${TS_HOST}'" "http://plex-caddy:8443/api/v1/days")"
[[ "$c1" == "401" ]] && pass "S15 missing Tailscale-User-Login (tagged device) denied -> 401" || fail "S15 expected 401, got $c1"

c2="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: outsider@example.com'" "http://plex-caddy:8443/api/v1/days")"
[[ "$c2" == "401" ]] && pass "S15 external share user denied -> 401" || fail "S15 expected 401, got $c2"

c3="$(status_from_ts "--header='Host: evil.example.com' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/api/v1/days")"
[[ "$c3" == "403" ]] && pass "S16 disallowed Host header denied -> 403" || fail "S16 expected 403, got $c3"

c4="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/admin/v1/audit")"
[[ "$c4" == "403" ]] && pass "S29 /admin/* blocked on App Origin (:8443) -> 403" || fail "S29 expected 403, got $c4"

c5="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8444/admin/v1/audit")"
[[ "$c5" == "401" ]] && pass "S07/S29 Admin Origin (:8444) still requires admin_token -> 401" || fail "S07/S29 expected 401, got $c5"

c6="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}' --header='Authorization: Bearer ${ADMIN_TOKEN}'" "http://plex-caddy:8444/admin/v1/audit")"
[[ "$c6" == "200" ]] && pass "S29 Admin Origin (:8444) with owner identity + admin_token -> 200" || fail "S29 expected 200, got $c6"

c7="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/api/v1/days")"
[[ "$c7" == "200" ]] && pass "S15 authorized owner via Tailscale Serve -> 200" || fail "S15 expected 200, got $c7"

c8="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/api/v1/tasks/google")"
[[ "$c8" == "200" ]] && pass "Functional live Google Tasks over Phase 2 stack via Squid -> 200" || fail "Expected 200, got $c8"

# ---------------------------------------------------------------------------
# S18 — Kill switch freezes App & Broker over Phase 2 ingress while keeping Admin Audit open
# ---------------------------------------------------------------------------
trap 'rm -f "$CONTROL_DIR/KILL_SWITCH" 2>/dev/null || true' EXIT
touch "$CONTROL_DIR/KILL_SWITCH"
sleep 1
k_app="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/api/v1/days")"
k_admin="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}' --header='Authorization: Bearer ${ADMIN_TOKEN}'" "http://plex-caddy:8444/admin/v1/audit")"
rm -f "$CONTROL_DIR/KILL_SWITCH"
sleep 2
k_rec="$(status_from_ts "--header='Host: ${TS_HOST}' --header='Tailscale-User-Login: ${OWNER_EMAIL}'" "http://plex-caddy:8443/api/v1/days")"
[[ "$k_app" == "503" && "$k_admin" == "200" && "$k_rec" == "200" ]] \
  && pass "S18 Phase 2 kill switch freezes App (503), keeps Admin Audit (200), recovers cleanly (200)" \
  || fail "S18 kill switch mismatch: app=$k_app admin=$k_admin recovered=$k_rec"

echo "=== All Phase 2 Tailscale Serve Security Gates Passed ==="
