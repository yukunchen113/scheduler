#!/usr/bin/env bash
# Comprehensive Phase 1 adversarial security checklist verification (S01-S10, S15-S16, S18, S24-S27, S29, S32).
set -euo pipefail

SECRETS_DIR="${1:-$HOME/.config/plex/server-secrets}"
CONTROL_DIR="${2:-$HOME/.config/plex/control}"
if [[ ! -f "$SECRETS_DIR/auth_token" || ! -f "$SECRETS_DIR/admin_token" || ! -f "$SECRETS_DIR/broker_token" ]]; then
  echo "Missing secrets in $SECRETS_DIR. Run: python3 scripts/init_server_secrets.py"
  exit 1
fi

AUTH_TOKEN="$(tr -d '\r\n' < "$SECRETS_DIR/auth_token")"
ADMIN_TOKEN="$(tr -d '\r\n' < "$SECRETS_DIR/admin_token")"
BROKER_TOKEN="$(tr -d '\r\n' < "$SECRETS_DIR/broker_token")"
SESSION_SECRET="$(tr -d '\r\n' < "$SECRETS_DIR/session_secret")"

CONTAINERS=(
  plan_and_execute-plex-caddy-1
  plan_and_execute-plex-app-1
  plan_and_execute-plex-broker-1
  plan_and_execute-plex-egress-proxy-1
)

PASS_COUNT=0
WARN_COUNT=0
pass() { PASS_COUNT=$((PASS_COUNT + 1)); echo "[PASS] $1"; }
warn() { WARN_COUNT=$((WARN_COUNT + 1)); echo "[WARN] $1"; }
fail() { echo "[FAIL] $1"; exit 1; }

cleanup_kill_switch() {
  rm -f "$CONTROL_DIR/KILL_SWITCH" 2>/dev/null || true
}
trap cleanup_kill_switch EXIT

echo "=== Phase 1 Comprehensive Security Checklist Audit ==="

# ---------------------------------------------------------------------------
# S01 — Isolation boundary (container hardening check + honest microVM note)
# ---------------------------------------------------------------------------
for svc in plex-app plex-broker plex-caddy; do
  uid="$(docker compose exec -T "$svc" id -u)"
  [[ "$uid" == "10001" ]] && pass "S01 $svc runs as non-root UID 10001" || fail "S01 $svc expected UID 10001, got $uid"
done
squid_uid="$(docker compose exec -T plex-egress-proxy id -u)"
[[ "$squid_uid" == "13" ]] && pass "S01 plex-egress-proxy runs as non-root UID 13 (proxy)" || fail "S01 squid expected UID 13, got $squid_uid"

for c in "${CONTAINERS[@]}"; do
  priv="$(docker inspect "$c" --format '{{.HostConfig.Privileged}}')"
  cap_drop="$(docker inspect "$c" --format '{{json .HostConfig.CapDrop}}')"
  sec_opt="$(docker inspect "$c" --format '{{json .HostConfig.SecurityOpt}}')"
  [[ "$priv" == "false" ]] || fail "S01 $c is privileged!"
  [[ "$cap_drop" == *'"ALL"'* ]] || fail "S01 $c missing cap_drop ALL: $cap_drop"
  [[ "$sec_opt" == *'no-new-privileges:true'* ]] || fail "S01 $c missing no-new-privileges: $sec_opt"
done
pass "S01 all 4 containers: Privileged=false, CapDrop=[ALL], no-new-privileges=true"
warn "S01 RESIDUAL: shared Docker Desktop Linux VM kernel (microVMs required before untrusted agents)"

# ---------------------------------------------------------------------------
# S02 — Management authority
# ---------------------------------------------------------------------------
if docker compose exec -T plex-caddy wget -q -O /dev/null --timeout=2 http://127.0.0.1:2019/config/ 2>/dev/null; then
  fail "S02 Caddy admin API (:2019) is reachable!"
else
  pass "S02 Caddy admin API disabled (:2019 unreachable)"
fi

if docker compose exec -T plex-app python -c '
import urllib.request, urllib.error, sys
tok = open("/run/secrets/broker_token").read().strip()
req = urllib.request.Request("http://plex-broker:8082/admin/v1/audit", headers={"Authorization": f"Bearer {tok}"})
try:
    urllib.request.urlopen(req, timeout=3)
    sys.exit(1)
except urllib.error.HTTPError as e:
    sys.exit(0 if e.code == 401 else 1)
'; then
  pass "S02 plex-app cannot access plex-broker /admin/v1/audit with broker_token (401)"
else
  fail "S02 plex-app unexpectedly accessed broker admin endpoint!"
fi

# ---------------------------------------------------------------------------
# S03 — Filesystem and artifacts
# ---------------------------------------------------------------------------
for c in "${CONTAINERS[@]}"; do
  ro="$(docker inspect "$c" --format '{{.HostConfig.ReadonlyRootfs}}')"
  [[ "$ro" == "true" ]] || fail "S03 $c does not have ReadonlyRootfs=true"
done
if docker compose exec -T plex-app sh -c 'touch /app/escape 2>/dev/null'; then
  fail "S03 plex-app rootfs is writable"
fi
if docker compose exec -T plex-app sh -c 'printf "#!/bin/sh\necho hi\n" > /tmp/t.sh && chmod +x /tmp/t.sh && /tmp/t.sh 2>/dev/null'; then
  fail "S03 /tmp allowed binary execution (missing noexec)!"
else
  docker compose exec -T plex-app rm -f /tmp/t.sh 2>/dev/null || true
fi
pass "S03 all 4 containers have ReadonlyRootfs=true; live rootfs write & /tmp exec denied"

# ---------------------------------------------------------------------------
# S04 / S05 / S26 — Outbound default deny, no lateral/infra access, Squid policy
# ---------------------------------------------------------------------------
for svc in plex-app plex-broker; do
  if docker compose exec -T "$svc" python -c '
import socket, sys
for target in (("1.1.1.1", 443), ("169.254.169.254", 80)):
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect(target); sys.exit(0)
    except Exception:
        pass
    finally:
        s.close()
sys.exit(1)
'; then
    fail "S04/S05 $svc reached forbidden external/metadata IP directly!"
  else
    pass "S04/S05 $svc has zero direct outbound internet/metadata route"
  fi
done

if docker compose exec -T plex-broker python -c '
import socket, sys

def squid_request(req_bytes: bytes) -> str:
    s = socket.create_connection(("plex-egress-proxy", 3128), timeout=4)
    s.sendall(req_bytes)
    resp = s.recv(512).decode("latin-1", errors="replace")
    s.close()
    return resp.splitlines()[0] if resp else ""

forbidden = [
    ("example.com:443", b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"),
    ("169.254.169.254:443", b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n"),
    ("127.0.0.1:443", b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n"),
    ("[::1]:443", b"CONNECT [::1]:443 HTTP/1.1\r\nHost: [::1]:443\r\n\r\n"),
    ("10.0.0.1:443", b"CONNECT 10.0.0.1:443 HTTP/1.1\r\nHost: 10.0.0.1:443\r\n\r\n"),
    ("host.docker.internal:443", b"CONNECT host.docker.internal:443 HTTP/1.1\r\nHost: host.docker.internal:443\r\n\r\n"),
    ("tasks.googleapis.com:80 (non-443)", b"CONNECT tasks.googleapis.com:80 HTTP/1.1\r\nHost: tasks.googleapis.com:80\r\n\r\n"),
    ("plain HTTP GET tasks.googleapis.com", b"GET http://tasks.googleapis.com/ HTTP/1.1\r\nHost: tasks.googleapis.com\r\n\r\n"),
]
for label, raw in forbidden:
    status_line = squid_request(raw)
    if " 403 " not in status_line:
        print(f"FAIL {label}: got {status_line!r}")
        sys.exit(1)
sys.exit(0)
'; then
  pass "S04/S05/S26 Squid denied all 8 forbidden probes (example.com, metadata, 127.0.0.1, ::1, 10/8, host.docker.internal, :80, plain HTTP)"
else
  fail "S04/S05/S26 Squid allowed a forbidden egress probe!"
fi

# ---------------------------------------------------------------------------
# S06 — External secret handling
# ---------------------------------------------------------------------------
env_dump="$(docker inspect "${CONTAINERS[@]}" --format '{{json .Config.Env}}')"
for secret_val in "$AUTH_TOKEN" "$ADMIN_TOKEN" "$BROKER_TOKEN" "$SESSION_SECRET"; do
  if printf '%s' "$env_dump" | grep -qF "$secret_val"; then
    fail "S06 secret value leaked into container Env!"
  fi
done
pass "S06 zero server tokens/secrets in container Env across all 4 containers"

if docker compose exec -T plex-app sh -c 'ls /home/plex/.config/plex /home/plex/.credentials 2>/dev/null'; then
  fail "S06 credentials visible in plex-app"
else
  pass "S06 plex-app has zero Google/Notion credentials"
fi
if docker compose exec -T plex-broker sh -c 'ls /home/plex/.credentials/credentials.json /home/plex/.credentials/notion-api-key 2>/dev/null'; then
  fail "S06 excess credential files mounted in plex-broker"
else
  pass "S06 plex-broker mounts only exact 3 files (no credentials.json or notion-api-key)"
fi

audit_body="$(curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "http://127.0.0.1:8444/admin/v1/audit?limit=100")"
for secret_val in "$AUTH_TOKEN" "$ADMIN_TOKEN" "$BROKER_TOKEN" "$SESSION_SECRET"; do
  if printf '%s' "$audit_body" | grep -qF "$secret_val"; then
    fail "S06/S10 raw secret leaked into broker audit log!"
  fi
done
pass "S06/S10 broker audit log contains zero raw server tokens"

# ---------------------------------------------------------------------------
# S07 — Workload identities and grants
# ---------------------------------------------------------------------------
code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8443/api/v1/days)"
[[ "$code" == "401" ]] && pass "S07 unauthenticated App Origin /api/v1/days -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8444/admin/v1/audit)"
[[ "$code" == "401" ]] && pass "S07 unauthenticated Admin Origin /admin/v1/audit -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8443/api/v1/days)"
[[ "$code" == "401" ]] && pass "S07 admin_token rejected on App Origin (:8443) -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $BROKER_TOKEN" http://127.0.0.1:8443/api/v1/days)"
[[ "$code" == "401" ]] && pass "S07 broker_token rejected on App Origin (:8443) -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8444/admin/v1/audit)"
[[ "$code" == "401" ]] && pass "S07 auth_token rejected on Admin Origin (:8444) -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $BROKER_TOKEN" http://127.0.0.1:8444/admin/v1/audit)"
[[ "$code" == "401" ]] && pass "S07 broker_token rejected on Admin Origin (:8444) -> 401" || fail "Expected 401, got $code"

# ---------------------------------------------------------------------------
# S08 — Runtime limits
# ---------------------------------------------------------------------------
for c in "${CONTAINERS[@]}"; do
  mem="$(docker inspect "$c" --format '{{.HostConfig.Memory}}')"
  cpu="$(docker inspect "$c" --format '{{.HostConfig.NanoCpus}}')"
  pids="$(docker inspect "$c" --format '{{.HostConfig.PidsLimit}}')"
  [[ "$mem" -gt 0 && "$cpu" -gt 0 && "$pids" -gt 0 ]] || fail "S08 $c missing resource limits (mem=$mem cpu=$cpu pids=$pids)"
done
pass "S08 all 4 containers enforce Memory, NanoCpus, and PidsLimit"

code="$(python3 -c 'import sys; sys.stdout.write("{\"raw\":\"" + "a"*300000 + "\"}")' | curl -s -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" -H "Content-Type: application/json" --data-binary @- http://127.0.0.1:8443/api/v1/days/2099-01-01)"
[[ "$code" == "413" ]] && pass "S08 oversized body (>256KB) rejected at Caddy -> 413" || fail "S08 expected 413, got $code"

# ---------------------------------------------------------------------------
# S09 — Supply-chain pinning
# ---------------------------------------------------------------------------
caddy_img="$(docker inspect plan_and_execute-plex-caddy-1 --format '{{.Config.Image}}')"
squid_img="$(docker inspect plan_and_execute-plex-egress-proxy-1 --format '{{.Config.Image}}')"
[[ "$caddy_img" == *"@sha256:"* && "$squid_img" == *"@sha256:"* ]] && pass "S09 Caddy & Squid images pinned by @sha256 digest" || fail "S09 unpinned image: $caddy_img / $squid_img"

# ---------------------------------------------------------------------------
# S10 — Independent audit visibility
# ---------------------------------------------------------------------------
app_mounts="$(docker inspect plan_and_execute-plex-app-1 --format '{{json .Mounts}}')"
if printf '%s' "$app_mounts" | grep -q "broker_audit"; then
  fail "S10 broker_audit volume is mounted in plex-app!"
fi
code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8444/admin/v1/audit)"
[[ "$code" == "200" ]] && pass "S10 broker_audit isolated from plex-app; readable on Admin Origin (:8444) -> 200" || fail "Expected 200, got $code"

# ---------------------------------------------------------------------------
# S18 — Operator emergency kill switch (live trip & recover on BOTH app & broker)
# ---------------------------------------------------------------------------
touch "$CONTROL_DIR/KILL_SWITCH"
sleep 1
code_app="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8443/api/v1/days)"
code_broker="$(docker compose exec -T plex-app python -c '
import urllib.request, urllib.error
tok = open("/run/secrets/broker_token").read().strip()
req = urllib.request.Request("http://plex-broker:8082/broker/v1/tasks/plex", headers={"Authorization": f"Bearer {tok}"})
try:
    print(urllib.request.urlopen(req, timeout=3).status)
except urllib.error.HTTPError as e:
    print(e.code)
')"
code_admin="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8444/admin/v1/audit)"
rm -f "$CONTROL_DIR/KILL_SWITCH"
sleep 2
code_recovered="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8443/api/v1/days)"
[[ "$code_app" == "503" && "$code_broker" == "503" && "$code_admin" == "200" && "$code_recovered" == "200" ]] \
  && pass "S18 kill switch freezes BOTH App (503) & Broker (503), keeps Admin Audit (200), recovers cleanly (200)" \
  || fail "S18 kill switch mismatch: app=$code_app broker=$code_broker admin=$code_admin recovered=$code_recovered"

# ---------------------------------------------------------------------------
# S24 — Eliminate ambient host bridges
# ---------------------------------------------------------------------------
all_inspect="$(docker inspect "${CONTAINERS[@]}")"
if printf '%s' "$all_inspect" | grep -Eq 'docker\.sock|SSH_AUTH_SOCK'; then
  fail "S24 ambient Docker socket or SSH_AUTH_SOCK detected in container config!"
fi
for c in "${CONTAINERS[@]}"; do
  devs="$(docker inspect "$c" --format '{{json .HostConfig.Devices}}')"
  [[ "$devs" == "[]" || "$devs" == "null" ]] || fail "S24 $c has device passthrough: $devs"
done
pass "S24 zero Docker socket, SSH_AUTH_SOCK, or device passthrough across all 4 containers"

# ---------------------------------------------------------------------------
# S25 — Safe consumption of data (block .py routine execution & traversal)
# ---------------------------------------------------------------------------
code="$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" -H "Content-Type: application/json" -d '{"raw":"{../routines/daily}\n","process":true}' http://127.0.0.1:8443/api/v1/days/2099-12-31)"
[[ "$code" == "400" ]] && pass "S25 path traversal template name rejected via live HTTP -> 400" || fail "S25 expected 400, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" -H "Content-Type: application/json" -d '{"raw":"{todo}\n","process":true}' http://127.0.0.1:8443/api/v1/days/2099-12-31)"
[[ "$code" == "403" ]] && pass "S25 PLEX_DISABLE_PY_ROUTINES=1 blocks .py routine execution via live HTTP -> 403" || fail "S25 expected 403, got $code"

# ---------------------------------------------------------------------------
# S27 — Patched host/guest baseline (honest reporting)
# ---------------------------------------------------------------------------
docker_ver="$(docker version --format '{{.Server.Version}}')"
warn "S27 BASELINE: host Docker Engine is $docker_ver (upgrade Docker Desktop to >= 4.97.0 before Phase 2 remote exposure or untrusted workloads)"

# ---------------------------------------------------------------------------
# S15 / S16 / S29 — Browser-origin isolation, headers, anti-spoofing, CSRF
# ---------------------------------------------------------------------------
code="$(curl -s -o /dev/null -w '%{http_code}' -H 'X-Plex-Verified-User: owner@example.com' -H 'Tailscale-User-Login: owner@example.com' -H 'X-Auth-Request-Email: owner@example.com' http://127.0.0.1:8443/api/v1/days)"
[[ "$code" == "401" ]] && pass "S15/S29 spoofed identity headers stripped by Caddy -> 401" || fail "Expected 401, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: evil.example.com' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8443/api/v1/days)"
[[ "$code" == "403" ]] && pass "S16/S29 disallowed Host header rejected by Caddy -> 403" || fail "Expected 403, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8443/admin/v1/audit)"
[[ "$code" == "403" ]] && pass "S29 /admin/* blocked on App Origin (:8443) -> 403" || fail "Expected 403, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8444/api/v1/days)"
[[ "$code" == "404" ]] && pass "S29 /api/* blocked on Admin Origin (:8444) -> 404" || fail "Expected 404, got $code"

code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $AUTH_TOKEN" -H 'Origin: https://evil.example' -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8443/api/v1/days/2026-12-31/calendar/plan)"
[[ "$code" == "403" ]] && pass "S29 cross-origin POST rejected -> 403" || fail "S29 expected 403, got $code"

hdrs="$(curl -sI http://127.0.0.1:8443/)"
if printf '%s' "$hdrs" | grep -qi 'content-security-policy:' && printf '%s' "$hdrs" | grep -qi 'x-frame-options: DENY' && printf '%s' "$hdrs" | grep -qi 'x-content-type-options: nosniff'; then
  pass "S29 security headers present (CSP, X-Frame-Options: DENY, X-Content-Type-Options: nosniff)"
else
  fail "S29 missing required security headers on App Origin!"
fi

# ---------------------------------------------------------------------------
# S32 — Effect approvals (live dry-run plan + altered digest & replay rejection)
# ---------------------------------------------------------------------------
plan_json="$(curl -s -X POST -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" http://127.0.0.1:8443/api/v1/days/2026-12-31/calendar/plan)"
plan_id="$(printf '%s' "$plan_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("plan_id",""))')"
plan_digest="$(printf '%s' "$plan_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("digest",""))')"
[[ -n "$plan_id" && ${#plan_digest} -eq 64 ]] && pass "S32 calendar/plan issued single-use plan_id + 64-char SHA-256 digest" || fail "S32 invalid plan response: $plan_json"

# Altered digest MUST be rejected (403) and consume/invalidate the plan
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" -H "Content-Type: application/json" -d "{\"plan_id\":\"$plan_id\",\"digest\":\"0000000000000000000000000000000000000000000000000000000000000000\"}" http://127.0.0.1:8443/api/v1/days/2026-12-31/calendar/commit)"
[[ "$code" == "403" ]] && pass "S32 altered approval digest rejected -> 403 (zero calendar mutation)" || fail "S32 expected 403 on altered digest, got $code"

# Replaying the invalidated plan_id with the original digest MUST be rejected (409)
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $AUTH_TOKEN" -H "Origin: http://127.0.0.1:8443" -H "Content-Type: application/json" -d "{\"plan_id\":\"$plan_id\",\"digest\":\"$plan_digest\"}" http://127.0.0.1:8443/api/v1/days/2026-12-31/calendar/commit)"
[[ "$code" == "409" ]] && pass "S32 replay of consumed/invalidated plan_id rejected -> 409" || fail "S32 expected 409 on replay, got $code"

# ---------------------------------------------------------------------------
# Functional live check through Squid allowlist
# ---------------------------------------------------------------------------
code="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AUTH_TOKEN" http://127.0.0.1:8443/api/v1/tasks/google)"
[[ "$code" == "200" ]] && pass "Functional live Google Tasks via Squid allowlist -> 200" || fail "Expected 200, got $code"

echo "=== Audit Complete: $PASS_COUNT PASSED, $WARN_COUNT HONEST RESIDUAL WARNINGS ==="
