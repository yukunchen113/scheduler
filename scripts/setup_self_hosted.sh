#!/usr/bin/env bash
# One-stop interactive setup & launcher for Self-Hosted Plex UI (Phase 1 Local + Phase 2 Tailscale Serve).
#
# Usage:
#   ./scripts/setup_self_hosted.sh              # Interactive mode selector
#   ./scripts/setup_self_hosted.sh --phase1     # Local MacBook loopback (127.0.0.1:8443 / :8444)
#   ./scripts/setup_self_hosted.sh --oauth      # Local + upstream Google OIDC (oauth2-proxy)
#   ./scripts/setup_self_hosted.sh --phase2     # Private remote HTTPS via Tailscale Serve (zero host ports)
#   ./scripts/setup_self_hosted.sh --help       # Show usage
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SECRETS_DIR="${HOME}/.config/plex/server-secrets"
CONTROL_DIR="${HOME}/.config/plex/control"
TS_ENV_FILE="${HOME}/.config/plex/tailscale.env"

usage() {
  cat <<'EOF'
Self-Hosted Plex UI — One-Stop Setup & Launcher

Usage:
  ./scripts/setup_self_hosted.sh [OPTION]

Options:
  --phase1   Initialize secrets, start Phase 1 local loopback stack (127.0.0.1:8443), and run Phase 1 audit
  --oauth    Configure upstream Google OIDC (oauth2-proxy) on local stack and start with --profile oauth
  --phase2   Guided Tailscale Serve setup (MagicDNS/HTTPS, ACL policy, one-use auth key), start Phase 2, and verify
  --help     Show this help message

Full walkthrough documentation: docs/self_hosted_setup.md
EOF
}

MODE=""
case "${1:-}" in
  --phase1) MODE="phase1" ;;
  --oauth)  MODE="oauth" ;;
  --phase2) MODE="phase2" ;;
  --help|-h) usage; exit 0 ;;
  "") ;;
  *) echo "Unknown option: $1"; usage; exit 1 ;;
esac

cd "$REPO_ROOT"

info()  { printf "\n==> %s\n" "$1"; }
warn()  { printf "[WARN] %s\n" "$1"; }
error() { printf "[ERROR] %s\n" "$1" >&2; exit 1; }

check_prereqs() {
  info "Checking prerequisites"
  command -v docker >/dev/null 2>&1 || error "Docker is not installed. Install Docker Desktop first."
  command -v python3 >/dev/null 2>&1 || error "python3 is not installed."
  docker info >/dev/null 2>&1 || error "Docker daemon is not running. Start Docker Desktop first."

  if [[ -f "/Applications/Docker.app/Contents/Info.plist" ]]; then
    dd_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' /Applications/Docker.app/Contents/Info.plist 2>/dev/null || echo '0.0.0')"
    echo "Docker Desktop version: $dd_ver"
    if ! python3 -c 'import sys; exit(0 if tuple(int(x) for x in sys.argv[1].split(".")[:3]) >= (4, 97, 0) else 1)' "$dd_ver"; then
      if [[ "$MODE" == "phase2" ]]; then
        error "S27 gate: Docker Desktop $dd_ver is older than 4.97.0. Upgrade Docker Desktop before enabling Phase 2 remote access."
      else
        warn "S27: Docker Desktop $dd_ver < 4.97.0. Acceptable for local Phase 1 testing, but upgrade before Phase 2."
      fi
    fi
  fi

  if [[ ! -f "${HOME}/.config/plex/config.json" ]]; then
    warn "${HOME}/.config/plex/config.json not found. Run 'plex setup' on the host if you want Google Calendar/Tasks sync."
  fi
  if [[ ! -f "${HOME}/.credentials/token.json" || ! -f "${HOME}/.credentials/token.pickle" ]]; then
    warn "Google OAuth tokens (~/.credentials/token.json or token.pickle) missing. Run 'plex --authenticate' on the host first for Google sync."
  fi
}

ensure_base_secrets() {
  local owner_email="${1:-}"
  info "Initializing file-based server secrets in ${SECRETS_DIR} (0700)"
  if [[ -n "$owner_email" ]]; then
    python3 "$REPO_ROOT/scripts/init_server_secrets.py" --email "$owner_email"
  else
    python3 "$REPO_ROOT/scripts/init_server_secrets.py"
  fi
}

setup_phase1() {
  check_prereqs
  ensure_base_secrets
  info "Stopping any Phase 2 Tailscale containers (if running)"
  PLEX_TAILSCALE_HOST="placeholder.ts.net" docker compose -f docker-compose.tailscale.yml down >/dev/null 2>&1 || true

  info "Building and starting Phase 1 local stack"
  docker compose up -d --build
  sleep 3

  info "Running live Phase 1 security checklist audit"
  ./scripts/verify_phase1_containers.sh

  cat <<EOF

Phase 1 is running locally (loopback only):
  App UI:      http://127.0.0.1:8443
  Login token: cat ${SECRETS_DIR}/auth_token
  Admin Audit: curl -H "Authorization: Bearer \$(cat ${SECRETS_DIR}/admin_token)" "http://127.0.0.1:8444/admin/v1/audit?limit=20"
  Kill switch: touch ${CONTROL_DIR}/KILL_SWITCH   (rm to resume)
EOF
}

setup_oauth() {
  check_prereqs
  read -rp "Allowed Google email for OIDC sign-in: " owner_email
  [[ -n "$owner_email" ]] || error "Email is required."
  read -rp "GCP Web OAuth Client ID (redirect URI: http://127.0.0.1:8443/oauth2/callback): " client_id
  [[ -n "$client_id" ]] || error "Client ID is required."
  read -rsp "GCP Web OAuth Client Secret (input hidden): " client_secret
  echo ""
  [[ -n "$client_secret" ]] || error "Client Secret is required."

  tmp_secret="$(mktemp)"
  chmod 600 "$tmp_secret"
  trap 'rm -f "$tmp_secret"' EXIT
  printf '%s' "$client_secret" > "$tmp_secret"
  python3 "$REPO_ROOT/scripts/init_server_secrets.py" \
    --email "$owner_email" \
    --oidc-client-id "$client_id" \
    --oidc-client-secret-file "$tmp_secret"
  rm -f "$tmp_secret"

  info "Starting local stack with upstream OAuth2 Proxy (--profile oauth)"
  PLEX_CADDYFILE=./docker/Caddyfile.oauth PLEX_TRUST_PROXY_USER=1 \
    docker compose --profile oauth --env-file "${HOME}/.config/plex/oauth.env" up -d --build
  echo "Open http://127.0.0.1:8443 to sign in with Google (${owner_email})."
}

setup_phase2() {
  check_prereqs

  # Load previously saved non-secret Phase 2 settings if present
  local default_tailnet=""
  local default_email=""
  local default_hostname="plex-ingress"
  if [[ -f "$TS_ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$TS_ENV_FILE" || true
    default_hostname="${PLEX_TAILSCALE_HOSTNAME:-plex-ingress}"
    default_email="${PLEX_OWNER_EMAIL:-}"
    if [[ -n "${PLEX_TAILSCALE_HOST:-}" ]]; then
      default_tailnet="${PLEX_TAILSCALE_HOST#${default_hostname}.}"
    fi
  fi

  cat <<'EOF'

========================================================================
Phase 2 — Private Tailscale Serve Setup Checklist
========================================================================
Before continuing, complete these 3 steps in https://console.tailscale.com/admin :

  1. DNS (https://console.tailscale.com/admin/dns):
       - Ensure MagicDNS is ON
       - Scroll down and click "Enable HTTPS"
       - Copy your Tailnet DNS name (e.g., tailXXXXX.ts.net)

  2. Access Controls (https://console.tailscale.com/admin/acls/file):
       - Replace the default allow-all policy with tailscale/policy.hujson
         (update the email in policy.hujson to your Tailscale login email)
       - Click "Save" (built-in allow/deny tests run automatically)

  3. One-Use Auth Key (https://console.tailscale.com/admin/settings/keys):
       - Click "Generate auth key..."
       - Reusable: OFF | Ephemeral: OFF | Expiration: 1 day
       - Tags: ON -> select "tag:plex-ingress"
       - Copy the generated tskey-auth-... string
========================================================================
EOF

  read -rp "Tailscale login email [${default_email:-you@example.com}]: " owner_email
  owner_email="${owner_email:-$default_email}"
  [[ -n "$owner_email" ]] || error "Tailscale login email is required."

  read -rp "Tailnet DNS name (e.g. tailXXXXX.ts.net) [${default_tailnet}]: " tailnet_dns
  tailnet_dns="${tailnet_dns:-$default_tailnet}"
  tailnet_dns="${tailnet_dns#https://}"
  tailnet_dns="${tailnet_dns%/}"
  [[ "$tailnet_dns" == *.ts.net ]] || error "Expected a *.ts.net domain (e.g. tailXXXXX.ts.net), got: $tailnet_dns"

  read -rp "Node hostname [${default_hostname}]: " node_hostname
  node_hostname="${node_hostname:-$default_hostname}"
  ts_host="${node_hostname}.${tailnet_dns}"

  ensure_base_secrets "$owner_email"

  # Only prompt for a new auth key if none exists yet or user wants to replace it
  local need_key="y"
  if [[ -s "${SECRETS_DIR}/tailscale_authkey" ]]; then
    read -rp "A tailscale_authkey file already exists. Replace it with a new key? [y/N]: " need_key
    need_key="${need_key:-n}"
  fi
  if [[ "$need_key" =~ ^[Yy]$ ]]; then
    read -rsp "Paste one-use tag:plex-ingress Tailscale auth key (input hidden): " ts_key
    echo ""
    [[ "$ts_key" == tskey-* ]] || error "Key should start with 'tskey-'."
    tmp_key="$(mktemp)"
    chmod 600 "$tmp_key"
    trap 'rm -f "$tmp_key"' EXIT
    printf '%s' "$ts_key" > "$tmp_key"
    python3 "$REPO_ROOT/scripts/init_server_secrets.py" \
      --email "$owner_email" \
      --tailscale-authkey-file "$tmp_key"
    rm -f "$tmp_key"
  fi

  # Persist non-secret Phase 2 configuration for easy restarts
  mkdir -p "${HOME}/.config/plex"
  cat > "$TS_ENV_FILE" <<EOF
PLEX_TAILSCALE_HOSTNAME=${node_hostname}
PLEX_TAILSCALE_HOST=${ts_host}
PLEX_OWNER_EMAIL=${owner_email}
EOF
  chmod 600 "$TS_ENV_FILE"
  echo "Saved Phase 2 config (non-secret) to ${TS_ENV_FILE}"

  info "Stopping Phase 1 local stack (if running)"
  docker compose down >/dev/null 2>&1 || true

  info "Building and starting Phase 2 Tailscale Serve stack (${ts_host})"
  export PLEX_TAILSCALE_HOSTNAME="$node_hostname"
  export PLEX_TAILSCALE_HOST="$ts_host"
  export PLEX_OWNER_EMAIL="$owner_email"
  docker compose -f docker-compose.tailscale.yml up -d --build

  info "Waiting for Tailscale Serve & Let's Encrypt TLS certificate (up to 60s)"
  for i in $(seq 1 20); do
    status_out="$(docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale tailscale status 2>&1 || true)"
    if [[ "$status_out" == *"$node_hostname"* && "$status_out" != *"tls-cert-pending"* && "$status_out" != *"Fetching TLS"* ]]; then
      echo "Tailscale node joined and HTTPS certificate is ready."
      break
    fi
    sleep 3
  done

  docker compose -f docker-compose.tailscale.yml exec -T plex-tailscale tailscale serve status || true

  info "Running Phase 2 security gate verification"
  ./scripts/verify_phase2_tailscale.sh

  cat <<EOF

Phase 2 is LIVE (zero host ports published, Funnel disabled):
  App UI (open on iPhone/Mac connected to Tailscale):
    https://${ts_host}

  Separate Admin / Audit Origin (requires Tailscale owner identity + admin_token):
    https://${ts_host}:8444/admin/v1/audit

  Restart later:
    docker compose --env-file ${TS_ENV_FILE} -f docker-compose.tailscale.yml up -d

  Emergency Kill Switch:
    touch ${CONTROL_DIR}/KILL_SWITCH   (rm to resume)
EOF
}

if [[ -z "$MODE" ]]; then
  cat <<'EOF'
Select setup mode:
  1) Phase 1 — Local MacBook only (http://127.0.0.1:8443)
  2) Phase 1 + Google OIDC (oauth2-proxy on 127.0.0.1:8443)
  3) Phase 2 — Private Remote HTTPS via Tailscale Serve (recommended for iPhone/remote)
EOF
  read -rp "Choice [1/2/3]: " choice
  case "$choice" in
    1) MODE="phase1" ;;
    2) MODE="oauth" ;;
    3) MODE="phase2" ;;
    *) error "Invalid selection." ;;
  esac
fi

case "$MODE" in
  phase1) setup_phase1 ;;
  oauth)  setup_oauth ;;
  phase2) setup_phase2 ;;
esac
