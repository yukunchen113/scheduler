# Standalone Security & Tailscale Platform (`gateway_stack/`)

A self-contained, zero-app-dependency Docker stack that owns **Tailscale Serve TLS**, **Caddy edge security**, **dynamic app route registration + leases + kill switch + audit (`platform-control`)**, and **shared deny-by-default outbound egress (`platform-egress`)**.

Applications (like Plex or any future dashboard/service) contain **zero Tailscale, Caddy, Squid, or TLS configuration**. They simply attach to the `gateway_apps` (`internal: true`) network and register via a 5-endpoint REST API.

---

## Simple REST Interface (Admin Origin `:8444`)

All endpoints (except `/v1/health`) require `Authorization: Bearer <admin_token>` **plus** authentic Tailscale owner identity verified at `platform-caddy`.

| Method & Path | Purpose |
| :--- | :--- |
| `GET /v1/health` | Health, kill-switch status, count of registered apps |
| `GET /v1/apps` | List active apps, leases, generations, and URLs |
| `POST /v1/apps` | Register or update an app route (SSRF-validated `http://<service>:<port>`, lease TTL, explicit audience) |
| `DELETE /v1/apps/{app_id}` | Immediately revoke an app route (fails closed on next request) |
| `GET /v1/audit` | Authoritative JSONL audit log of all registrations, revocations, and denials |

### Example: Register Any New App Container

1. Attach your app container to the external `gateway_apps` (`internal: true`) network (zero host ports).
2. Register it with one CLI call (or `PlatformClient` in Python):
   ```bash
   python3 -m gateway_stack.control.client \
     --url "https://<your-host>:8444" \
     --token-file ~/.config/plex/server-secrets/admin_token \
     register myapp http://myapp:8000 you@example.com --ttl 86400
   ```
3. Open `https://<your-host>/apps/myapp/` (or `/` if `--default` was passed).
4. Revoke anytime:
   ```bash
   python3 -m gateway_stack.control.client \
     --url "https://<your-host>:8444" \
     --token-file ~/.config/plex/server-secrets/admin_token \
     revoke myapp
   ```
