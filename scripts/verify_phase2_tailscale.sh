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

# Negative test inside plex-tailscale -> plex-caddy: missing header (tagged device) & wrong user (external share) denied
docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale sh -c "
  set -e
  c1=\$(wget -S -O /dev/null --header=\"Host: ${TS_HOST}\" http://plex-caddy:8443/api/v1/days 2>&1 | awk '/HTTP\\//{code=\$2} END{print code}')
  c2=\$(wget -S -O /dev/null --header=\"Host: ${TS_HOST}\" --header=\"Tailscale-User-Login: outsider@example.com\" http://plex-caddy:8443/api/v1/days 2>&1 | awk '/HTTP\\//{code=\$2} END{print code}')
  c3=\$(wget -S -O /dev/null --header=\"Host: evil.example.com\" --header=\"Tailscale-User-Login: ${OWNER_EMAIL}\" http://plex-caddy:8443/api/v1/days 2>&1 | awk '/HTTP\\//{code=\$2} END{print code}')
  [ \"\$c1\" = \"401\" ] && [ \"\$c2\" = \"401\" ] && [ \"\$c3\" = \"403\" ]
" && pass "S15/S16 Caddy denies tagged device (401), external share user (401), and bad Host (403)" || fail "S15/S16 Caddy failed negative header/host checks!"

# ---------------------------------------------------------------------------
# S18 — Kill switch freezes App & Broker over Phase 2 ingress
# ---------------------------------------------------------------------------
touch "$CONTROL_DIR/KILL_SWITCH"
sleep 1
trap 'rm -f "$CONTROL_DIR/KILL_SWITCH" 2>/dev/null || true' EXIT
if [[ -n "$TS_HOST" ]]; then
  code="$(curl -s -o /dev/null -w '%{http_code}' "https://${TS_HOST}/api/v1/days" || echo '000')"
  [[ "$code" == "503" ]] && pass "S18 kill switch freezes https://${TS_HOST} -> 503" || fail "S18 expected 503 on https://${TS_HOST}, got $code"
fi
rm -f "$CONTROL_DIR/KILL_SWITCH"
sleep 2

echo "=== Phase 2 Tailscale Serve Security Checks Passed ==="
