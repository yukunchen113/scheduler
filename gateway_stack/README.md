# Standalone Security & Tailscale Gateway (`gateway_stack/`)

A self-contained, zero-app-dependency Docker stack where **Tailscale runs as its own dedicated gateway process (`platform-tailscale`)** fronting all tailnet connections, backed by **Caddy edge security (`platform-caddy`)**, **dynamic app route registration + streaming data-plane proxy + leases + kill switch + audit (`platform-control`)**, and **shared deny-by-default outbound egress (`platform-egress`)**.

Applications (Plex, dashboards, future agent-built services) contain **zero Tailscale, Caddy, Squid, or TLS configuration**. They attach to internal Docker networks (`gateway_apps`, optional `gateway_admin`, optional `gateway_egress`) with **zero published host ports** and register through a 5-endpoint REST API.

---

## Supported Data Transports (Arbitrary Blobs & Streams)

Every registered route supports arbitrary binary or text payloads with zero application coupling:

| Transport | Behavior | Live Revocation / Lease Cutoff (`I5`/`S17`) |
| :--- | :--- | :--- |
| **HTTP Request / Response** | Streaming binary blobs up to 50 MB (`Content-Length` or `Transfer-Encoding: chunked`), 64 KB chunks, zero full-body RAM buffering | Checked before dispatch and during streaming |
| **Server-Sent Events (SSE)** | `text/event-stream` forwarded chunk-by-chunk (`flush_interval -1`, immediate flush) | Active streams cut off within `<= 0.25s` of revoke, lease expiry, or `KILL_SWITCH` |
| **WebSockets** | Full-duplex `101 Switching Protocols` bidirectional frame tunnel | Active tunnels closed within `<= 0.25s` of revoke, lease expiry, or `KILL_SWITCH` |
| **gRPC (HTTP/2 `h2c`)** | Schema-agnostic raw binary gRPC (`:8092`) supporting Unary, Server-Streaming, Client-Streaming, and Bidi-Streaming (Protobuf or Pydantic-over-gRPC) | Active streams canceled within `<= 0.25s` of revoke, lease expiry, or `KILL_SWITCH` |

---

## Origin & Realm Isolation (`S29`)

| Origin | Port | Serves | Network |
| :--- | :--- | :--- | :--- |
| **App Origin** | `:443` (`platform-caddy:8443 -> platform-control:8090` HTTP/SSE/WS & `:8092` h2c gRPC) | `realm="app"` routes (`/` for default app, `/apps/<id>/...` for others, `/pkg.Service/Rpc` for gRPC); `/admin/*` blocked (`403`) | `gateway_apps` (`internal: true`) |
| **Admin Origin** | `:8444` (`platform-caddy:8444 -> platform-control:8091`) | Control API (`/v1/*`) + `realm="admin"` routes (`/apps/<id>/...`, e.g., `plex-broker`) | `gateway_admin` (`internal: true`) |

`platform-control` also enforces `PLATFORM_TRUSTED_EDGE_HOST=platform-caddy` on HTTP (`:8090/:8091`) and gRPC (`:8092`), rejecting (`403` / `PERMISSION_DENIED`) any direct lateral TCP connection from `gateway_apps` or `gateway_admin` containers trying to bypass Caddy and forge identity headers.

---

## Simple REST Interface (Admin Origin `:8444`)

All endpoints (except `/v1/health`) require `Authorization: Bearer <admin_token>` **plus** authentic Tailscale owner identity verified at `platform-caddy`.

| Method & Path | Purpose |
| :--- | :--- |
| `GET /v1/health` | Health, kill-switch status, count of registered apps |
| `GET /v1/apps` | List active apps (both `app` and `admin` realms), leases, generations, and URLs |
| `POST /v1/apps` | Register or update a route (SSRF-validated `http://<service>:<port>`, optional `grpc_upstream`, `realm`: `app\|admin`, lease TTL, explicit audience) |
| `DELETE /v1/apps/{app_id}` | Immediately revoke a route and terminate any open SSE, WebSocket, or gRPC streams |
| `GET /v1/audit` | Authoritative JSONL audit log of all registrations, revocations, and denials |

---

## Running & Registering Apps (e.g., Plex HTTP + gRPC)

1. **Start the standalone gateway once per host** (reuses `plan_and_execute_tailscale_state` by default when migrating from Phase 2):
   ```bash
   source ~/.config/plex/tailscale.env
   PLATFORM_TAILSCALE_HOSTNAME="${PLEX_TAILSCALE_HOSTNAME}" \
   PLATFORM_TAILSCALE_HOST="${PLEX_TAILSCALE_HOST}" \
   PLATFORM_OWNER_EMAIL="${PLEX_OWNER_EMAIL}" \
   docker compose -f gateway_stack/docker-compose.yml up -d --build
   ```

2. **Start any pure application stack** (e.g., Plex):
   ```bash
   docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.plex-app.yml up -d --build
   ```

3. **Register the app (`realm=app`, HTTP + gRPC) and optional admin service (`realm=admin`)**:
   ```bash
   python3 -m gateway_stack.control.client \
     --url "https://${PLEX_TAILSCALE_HOST}:8444" \
     --token-file ~/.config/plex/server-secrets/admin_token \
     register plex http://plex-app:8081 "${PLEX_OWNER_EMAIL}" \
     --grpc-upstream http://plex-app:50051 --ttl 604800 --default

   python3 -m gateway_stack.control.client \
     --url "https://${PLEX_TAILSCALE_HOST}:8444" \
     --token-file ~/.config/plex/server-secrets/admin_token \
     register plex-broker http://plex-broker:8082 "${PLEX_OWNER_EMAIL}" --ttl 604800 --realm admin
   ```

4. **Call Plex over TLS gRPC through the Tailscale Gateway**:
   ```bash
   python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" health
   python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" days
   python3 -m plex.server.grpc_client --target "${PLEX_TAILSCALE_HOST}:443" google-tasks
   ```

5. **Revoke anytime** (cuts open SSE, WebSocket, and gRPC streams immediately):
   ```bash
   python3 -m gateway_stack.control.client \
     --url "https://${PLEX_TAILSCALE_HOST}:8444" \
     --token-file ~/.config/plex/server-secrets/admin_token \
     revoke plex
   ```
