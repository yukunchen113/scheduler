# Plan & Execute (Plex) — System Architecture & Agent Handoff Guide

> **Audience**: Future engineers and autonomous coding agents working in this repository.
> **Last Updated**: January 1, 2027 (verified live on macOS with Docker Desktop 4.99.0, Tailscale 1.104.7, Caddy 2.11.9, Squid 6.13, `sbx` 0.57.0).

---

## 1. High-Level Architecture

The system strictly separates **Infrastructure / Security / Tailscale Ingress** (`gateway_stack/`) from **Application Business Logic** (`docker-compose.plex-app.yml`), **Credential Brokering** (`plex-broker`), **Autonomous Agent Execution** (`plex-sandbox`), and **Cross-Platform Client UI** (`frontend/` React Native + Expo).

```mermaid
flowchart TD
    subgraph Clients["Clients (Tailnet Members Only)"]
        RN["React Native / Expo App<br/>(iOS + Live Activities, Web/Desktop)"]
        GRPC["Python gRPC CLI / SDK<br/>(PlexGrpcClient + Pydantic)"]
        OP["Operator CLI<br/>(PlatformClient :8444)"]
    end

    subgraph Gateway["Standalone Security Gateway Stack (gateway_stack/)"]
        TS["platform-tailscale<br/>(Tailscale Serve TLS :443 & :8444<br/>tailnet-only, NO Funnel)"]
        CADDY["platform-caddy<br/>(:8443 App Origin, :8444 Admin Origin<br/>h1/h2/h2c, Host & Owner Allowlist, HSTS/CSP)"]
        CTRL["platform-control<br/>:8091 Control API + Admin Realm<br/>:8090 HTTP/Blobs/SSE/WebSockets<br/>:8092 Native h2c gRPC Raw-Bytes Proxy"]
        SQUID["platform-egress<br/>(Squid :3128 Deny-by-Default<br/>RFC1918/Metadata/IPv6 Blocked)"]
    end

    subgraph PlexApp["Decoupled Plex Application Stack (docker-compose.plex-app.yml)"]
        APP["plex-app (ZERO credentials, ZERO WAN)<br/>:8081 HTTP/REST + Static UI<br/>:50051 Native gRPC (Pydantic Schemas)"]
        BROKER["plex-broker (Holds OAuth/Notion Tokens)<br/>:8082 Typed Operations + Two-Step Calendar Digest<br/>/admin/v1/* (Admin Realm ONLY)"]
    end

    subgraph Sandbox["Phase 3 Agent Isolation"]
        SBX["plex-sandbox (sbx microVM)<br/>Separate Linux Kernel + Guest Docker<br/>No Host Mounts / SSH / Skills"]
    end

    RN -->|"HTTPS / JSON / SSE"| TS
    GRPC -->|"HTTPS / HTTP2 gRPC"| TS
    OP -->|"HTTPS :8444 + admin_token"| TS
    TS -->|"platform_ingress (internal)"| CADDY
    CADDY -->|"platform_control_net (internal)"| CTRL
    CTRL -->|"gateway_apps (internal)"| APP
    CTRL -->|"gateway_admin (internal)"| BROKER
    APP -->|"plex_broker_net (internal)"| BROKER
    BROKER -->|"gateway_egress (internal)"| SQUID
    SQUID -->|"platform_wan (allowlisted 6 domains)"| EXT["Google APIs & Notion API"]
```

---

## 2. Core Design Principles & Trust Boundaries

1. **Zero Published Host Ports**: Neither `gateway_stack/` nor `docker-compose.plex-app.yml` publishes any host ports (`ports:` is completely absent). All remote access enters exclusively through `platform-tailscale` (`TS_USERSPACE=true`, `tailnet only`, no Funnel, no SSH, no subnet routes).
2. **Application Decoupling**: `gateway_stack/` has **zero knowledge** of Plex or any application schema. Any new container stack simply attaches to the external `gateway_apps` (`internal: true`) network and registers itself via `POST :8444/v1/apps`.
3. **Strict Origin & Realm Isolation (`S29`)**:
   - **App Origin (`:443` → `platform-caddy:8443` → `platform-control:8090` / `:8092`)**: Serves `realm="app"` routes only. `/admin/*` is unconditionally blocked (`403`), and `realm="admin"` apps return `404`.
   - **Admin Origin (`:8444` → `platform-caddy:8444` → `platform-control:8091`)**: Separate browser origin serving Control API (`/v1/*`) and `realm="admin"` apps (`/apps/plex-broker/...`).
4. **Lateral Header-Spoof Protection (`S02`/`S05`/`S14`)**: `platform-control` enforces `PLATFORM_TRUSTED_EDGE_HOST=platform-caddy` on **all three listeners** (`:8090`, `:8091`, `:8092`). Any direct TCP connection from a compromised container on `gateway_apps` or `gateway_admin` is immediately rejected (`403 untrusted_edge` / `PERMISSION_DENIED`) and audited.
5. **Credential Isolation (`R4`/`S06`/`I6`)**: `plex-app` has **zero** Google or Notion OAuth credentials and **zero** internet access. Only `plex-broker` holds tokens, and `plex-broker` can only reach the internet through `platform-egress` (Squid allowlisting 6 exact Google/Notion HTTPS domains while denying all RFC1918/loopback/link-local/metadata/IPv6 IPs).
6. **Two-Step Digest Approval for High-Impact Mutations (`R11`/`S32`)**: Calendar pushes cannot execute directly; `plex-app` requests a deterministic plan + SHA-256 digest from `plex-broker` (`/broker/v1/calendar/plan`) and must confirm with the exact `(plan_id, digest)` (`/broker/v1/calendar/commit`).
7. **Live Revocation & Emergency Kill Switch (`I5`/`S17`/`S18`)**:
   - Touching `~/.config/plex/control/KILL_SWITCH` immediately returns `503` / `UNAVAILABLE` on the App Data Plane while keeping Admin Origin (`:8444`) available for audit & incident response.
   - Revoking an app (`DELETE /v1/apps/{id}`), expiring its lease, or flipping `KILL_SWITCH` terminates active **SSE streams, WebSocket tunnels, and gRPC streams within `<= 0.25s`**.
8. **Supply-Chain Hardening (`S09`/`S27`)**:
   - All Docker base images and upstream containers (`tailscale`, `caddy`, `ubuntu/squid`, `python:3.10-slim`) are pinned by immutable `@sha256:` digests.
   - All Python Docker dependencies are installed with `pip install --no-deps --require-hashes` ([docker/requirements.lock](file:///Users/ychen/projects/plan_and_execute/docker/requirements.lock), [gateway_stack/requirements.lock](file:///Users/ychen/projects/plan_and_execute/gateway_stack/requirements.lock)).
   - All GitHub Actions in [.github/workflows/ci.yml](file:///Users/ychen/projects/plan_and_execute/.github/workflows/ci.yml) are pinned to 40-char commit SHAs.
   - Every container runs `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, non-root UID `10001` (or `13` for Squid), `noexec,nosuid` tmpfs, and CPU/RAM/PID limits.

---

## 3. Supported Data Transports Through the Gateway

| Transport | Gateway Listener | Capabilities | Live Cutoff (`I5`/`S17`) |
| :--- | :--- | :--- | :--- |
| **HTTP Request / Response** | `platform-control:8090` | Arbitrary binary blobs up to 50 MB (`Content-Length` or `Transfer-Encoding: chunked`), 64 KB chunked streaming | Checked on dispatch & during stream |
| **Server-Sent Events (SSE)** | `platform-control:8090` | `text/event-stream`, Caddy `flush_interval -1`, immediate flush | `<= 0.25s` EOF on revoke/expiry/kill |
| **WebSockets** | `platform-control:8090` | Full-duplex `101 Switching Protocols` bidirectional frame pump | `<= 0.25s` close on revoke/expiry/kill |
| **Native gRPC (HTTP/2 `h2c`)** | `platform-control:8092` | Schema-agnostic raw bytes (`GenericRpcHandler`), Unary + Server/Client/Bidi streaming | `<= 0.25s` stream cancel on revoke/expiry/kill |

---

## 4. Network Topology

| Docker Network | Internal? | Attached Containers | Purpose |
| :--- | :--- | :--- | :--- |
| `platform_wan` | No | `platform-tailscale`, `platform-egress` | Outbound Tailscale control plane + allowlisted Squid egress ONLY |
| `platform_ingress` | `true` | `platform-tailscale`, `platform-caddy` | Tailscale Serve -> Caddy edge |
| `platform_control_net` | `true` | `platform-caddy`, `platform-control` | Trusted edge -> Control/Data Plane (enforced by peer IP) |
| `gateway_apps` (shared) | `true` | `platform-control`, `plex-app`, *(future apps)* | App-realm data plane (HTTP + gRPC) |
| `gateway_admin` (shared) | `true` | `platform-control`, `plex-broker`, *(future admin services)* | Admin-realm `:8444` proxy |
| `gateway_egress` (shared) | `true` | `platform-egress`, `plex-broker` | Allowlisted Squid proxy egress |
| `plex_broker_net` | `true` | `plex-app`, `plex-broker` | Private app-to-broker channel (`broker_token` auth) |

---

## 5. Repository Map

| Path | Responsibility |
| :--- | :--- |
| [gateway_stack/](file:///Users/ychen/projects/plan_and_execute/gateway_stack/) | Standalone Security & Tailscale Gateway (named `gateway_stack/`, NOT `platform/`, to avoid colliding with Python stdlib `platform`). Contains `docker-compose.yml`, `Caddyfile`, `serve-config.json`, `squid.conf`, `Dockerfile`, `requirements.lock`, and `control/{server.py,grpc_proxy.py,client.py}`. |
| [docker-compose.plex-app.yml](file:///Users/ychen/projects/plan_and_execute/docker-compose.plex-app.yml) | Decoupled Plex app stack (`plex-app` + `plex-broker` only). |
| [plex/server/](file:///Users/ychen/projects/plan_and_execute/plex/server/) | `app.py` (HTTP UI/REST + launches gRPC), `grpc_server.py` (`/plex.v1.PlexService/*`), `grpc_client.py` (typed TLS gRPC SDK/CLI), `schemas.py` (Pydantic v1/v2 models), `broker.py` (credentialed broker), `security.py`, `static/` (fallback lightweight web UI). |
| [plex/control_plane/](file:///Users/ychen/projects/plan_and_execute/plex/control_plane/) | Phase 3 domain entities, policy/grant engine, atomic quotas, audit store, and `SbxComputeProvider` enforcing invariants `I1–I11`. |
| [frontend/](file:///Users/ychen/projects/plan_and_execute/frontend/) | Universal React Native + Expo frontend targeting iOS (with Live Activity bridge + Dynamic Island preview) and Web/Desktop, speaking typed schemas to the Plex server over Tailscale. |
| [scripts/](file:///Users/ychen/projects/plan_and_execute/scripts/) | `setup_self_hosted.sh` (one-stop setup), `init_server_secrets.py`, `agent_sandbox.sh` (`plex-sandbox` 2-word microVM launcher), `evaluate_phase3_sandbox.sh`, `verify_phase1_local.sh`, `verify_phase2_tailscale.sh`. |
| [tailscale/policy.hujson](file:///Users/ychen/projects/plan_and_execute/tailscale/policy.hujson) | Least-privilege Tailnet Grants policy (owner-only access to `tag:plex-ingress:443,8444`, zero allow-all, zero Funnel, automated policy tests). |
| [tests/unit/](file:///Users/ychen/projects/plan_and_execute/tests/unit/) | Full pytest suite covering core schedule engine, server security, Phase 3 control plane (`I1–I11`), gateway HTTP/Blobs/SSE/WS (`test_platform_gateway.py`), and Pydantic + gRPC (`test_grpc_gateway.py`). |
| [docs/](file:///Users/ychen/projects/plan_and_execute/docs/) | `ARCHITECTURE.md` (this doc), `self_hosted_setup.md` (operator walkthrough), `self_hosted_ui_plan.md` (full security checklist `S01–S32`), `phase3_sandbox_evaluation.md` (live `sbx` audit). |

---

## 6. Operational Quick Reference

### Start / Restart the Decoupled Production Stack
```bash
source ~/.config/plex/tailscale.env

# 1. Standalone Tailscale + Security Gateway (reuses plan_and_execute_tailscale_state volume)
PLATFORM_TAILSCALE_HOSTNAME="${PLEX_TAILSCALE_HOSTNAME}" \
PLATFORM_TAILSCALE_HOST="${PLEX_TAILSCALE_HOST}" \
PLATFORM_OWNER_EMAIL="${PLEX_OWNER_EMAIL}" \
docker compose -f gateway_stack/docker-compose.yml up -d --build

# 2. Pure Plex Application Stack
docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.plex-app.yml up -d --build

# 3. Register Plex (HTTP + gRPC) and Plex Broker (Admin Realm)
python3 -m gateway_stack.control.client \
  --url "https://${PLEX_TAILSCALE_HOST}:8444" \
  --token-file ~/.config/plex/server-secrets/admin_token \
  register plex http://plex-app:8081 "${PLEX_OWNER_EMAIL}" \
  --grpc-upstream http://plex-app:50051 --ttl 604800 --default

python3 -m gateway_stack.control.client \
  --url "https://${PLEX_TAILSCALE_HOST}:8444" \
  --token-file ~/.config/plex/server-secrets/admin_token \
  register plex-broker http://plex-broker:8082 "${PLEX_OWNER_EMAIL}" \
  --ttl 604800 --realm admin
```

### Call Plex via gRPC CLI (TLS over Tailscale)
```bash
source ~/.config/plex/tailscale.env
python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" health
python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" days
python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" get-day 2026-12-30
python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" watch-day 2026-12-30
```

### Run & Verify the Expo React Native Frontend
```bash
cd frontend
PATH="/opt/homebrew/bin:$PATH" npx expo start
# Press 'w' for Web/Desktop, or scan the QR code in Expo Go on your iPhone (with Tailscale on).

# Built-in Expo agentic verification (boots worktree-bound iOS simulator, checks errors, saves screenshot):
PATH="/opt/homebrew/bin:$PATH" npx @expo/agent-cli status
PATH="/opt/homebrew/bin:$PATH" npx @expo/agent-cli typecheck
PATH="/opt/homebrew/bin:$PATH" npx @expo/agent-cli smoke --ios
```

### Emergency Kill Switch
```bash
touch ~/.config/plex/control/KILL_SWITCH   # Freeze App Origin (503/UNAVAILABLE); Admin :8444 stays open
rm -f ~/.config/plex/control/KILL_SWITCH   # Restore immediately
```

### Run Tests & Pre-Commit Checks
```bash
/Users/ychen/anaconda3/bin/pytest -v
```

---

## 7. Conventions & Gotchas for Future Agents

- **Never commit secrets or real tailnet hostnames** (e.g., `*.ts.net` tailnet IDs, tokens, or emails from `~/.config/plex/`). Always keep host-specific values in `~/.config/plex/tailscale.env` and `~/.config/plex/server-secrets/` (`0700`).
- **Node version on this MacBook**: `/usr/local/bin/node` is Node 18; `/opt/homebrew/bin/node` is **Node 24.3.0**. Always put `/opt/homebrew/bin` first on `PATH` when running `npm` / `npx expo`.
- **Python environment**: Local conda Python is `/Users/ychen/anaconda3/bin/python` (Python 3.10.9, `pydantic 1.10.22`, `grpcio 1.60.0`), while Docker uses `python:3.10-slim` (`pydantic 2.14.4`, `grpcio 1.86.1`). Keep `plex/server/schemas.py` compatible with both Pydantic v1 and v2, and ensure any package added to `docker/requirements.lock` supports Python `>=3.10` with exact PyPI SHA-256 hashes.
- **iOS Live Activities**: Expo Go supports instant live UI testing + our in-app Live Activity / Dynamic Island preview bar, while native iOS Lock Screen / Dynamic Island `ActivityKit` widgets require an Expo Development Build (`npx expo prebuild --platform ios` + Xcode signing with `NSSupportsLiveActivities: true`, already configured in `frontend/app.json`).
- **Caddy config reload**: Modifying bind-mounted `gateway_stack/Caddyfile` requires `docker restart gateway_stack-platform-caddy-1` (since Caddy's admin API is intentionally disabled via `admin off`).
