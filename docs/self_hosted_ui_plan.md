# Plex Self-Hosted UI & Hardened Container Architecture Plan

**Status:** Phase 1 Hardened Local Prototype (Upstream Caddy + OAuth2 Proxy + Squid)
**Date:** December 31, 2026
**Aligned With:** *Secure Agent Execution Environment* (Invariants `I1–I11`, Gates `S01–S32`)

---

## 1. Objective, Scope & Explicit Non-Goals

Run a self-hosted, mobile-first Plex UI and schedule engine locally on MacBook first, adopting **digest-pinned official upstream components** (`Caddy`, `OAuth2 Proxy`, `Squid`) rather than hand-rolled reverse proxies or unsigned-JWT OAuth handlers, and enforcing real network/credential/origin boundaries from Day 1.

### Explicit Trust Scope & Named Residual Risks (Honest Exclusions)
- **What this prototype IS:** A hardened personal Plex web UI + isolated Google Calendar/Tasks broker running locally on `127.0.0.1`.
- **What this prototype is NOT (explicit adoption blockers before autonomous/untrusted agents):**
  1. **Shared-kernel Docker Desktop (`24.0.7` / `Compose v2.23.3-desktop.2`):** Plain Docker Desktop shares a single Linux VM kernel and is behind the patched baseline (`Docker Desktop >= 4.97.0` / `Docker Sandboxes >= 0.55.0`). **Not a hostile-agent boundary (`S01`, `S27` = BLOCKED for untrusted agents).**
  2. **Personal MacBook + real private data:** Mounting real `daily/` files and real Google OAuth tokens on a daily-driver laptop violates Section 1's *"public-data-only, disposable low-authority host"* gate for untrusted agents. Acceptable only for your own trusted Plex app while explicitly recorded as residual risk.
  3. **No multi-tenant control plane yet:** `Workspace`, `Workload`, `ProviderBinding` generation fencing (`I4`), `ResourceBudget` reservations (`I7`), `Operation`/`Idempotency-Key` reconciliation (`S11`), and Tailscale Serve (`Phase 2`) are not implemented yet.

---

## 2. Container Topology & Pinned Upstream Components

```mermaid
flowchart TD
    B1["Browser — App Origin<br/>http://127.0.0.1:8443"] --> CADDY
    B2["Operator — Separate Admin Origin<br/>http://127.0.0.1:8444"] --> CADDY

    subgraph Ingress["Upstream Trusted Ingress (Caddy + optional OAuth2 Proxy)"]
        CADDY["plex-caddy (caddy:2-alpine@sha256:003a9780...)<br/>- admin off (S02)<br/>- Host allowlist (anti-DNS-rebinding, S16)<br/>- CSP / X-Frame-Options / 256KB body cap<br/>- Strips spoofed X-Plex-* / Tailscale-* headers<br/>- Enforces separate App (:8443) vs Admin (:8444) origins"]
        OAUTH["plex-oauth2-proxy (--profile oauth)<br/>oauth2-proxy:v7.12.0@sha256:786bed0f...<br/>- Full Google OIDC discovery + JWKS verify + PKCE"]
        CADDY -. "forward_auth (optional)" .-> OAUTH
    end

    CADDY -- "app_net (internal: true)" --> APP
    CADDY -- "admin_net (internal: true, /admin/* ONLY)" --> BRK

    subgraph AppBoundary["Credential-Free App Workload"]
        APP["plex-app (python:3.10-slim@sha256:6ff50646...)<br/>- ZERO internet egress<br/>- ZERO Google/Notion credentials<br/>- Mounts: ./daily (rw), ./routines (ro), 0444 secret files<br/>- .py routine subprocess exec DISABLED (S25)"]
    end

    APP -- "broker_net (internal: true)" --> BRK

    subgraph BrokerBoundary["Isolated Credential Broker"]
        BRK["plex-broker (python:3.10-slim@sha256:6ff50646...)<br/>- ZERO direct internet route<br/>- Mounts ONLY 3 exact files (config.json, token.json, token.pickle :ro)<br/>- Writable broker_tokens volume (PLEX_NON_INTERACTIVE=1)<br/>- Two-step SHA-256 digest approval for GCal push (S32)<br/>- Independent JSONL audit log + separate admin_token"]
    end

    BRK -- "broker_egress_net (internal: true, HTTPS_PROXY)" --> SQUID

    subgraph EgressBoundary["Upstream Deny-by-Default Egress Proxy"]
        SQUID["plex-egress-proxy (ubuntu/squid@sha256:6a097f68...)<br/>- Denies RFC1918 / loopback / 169.254.169.254 / IPv6 ULA<br/>- Allows CONNECT :443 ONLY to googleapis.com & api.notion.com"]
    end

    SQUID -- "egress_net" --> EXT["External APIs"]
```

### Pinned Component Inventory (`S09`)
- **Python runtime:** `python:3.10-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d` + exact lockfile [`docker/requirements.lock`](file:///Users/ychen/projects/plan_and_execute/docker/requirements.lock)
- **Ingress reverse proxy:** `caddy@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0` (`v2.11.9`, [`docker/Caddyfile`](file:///Users/ychen/projects/plan_and_execute/docker/Caddyfile), [`docker/Caddyfile.oauth`](file:///Users/ychen/projects/plan_and_execute/docker/Caddyfile.oauth), [`docker/Caddyfile.tailscale`](file:///Users/ychen/projects/plan_and_execute/docker/Caddyfile.tailscale))
- **OIDC / OAuth proxy:** `quay.io/oauth2-proxy/oauth2-proxy@sha256:786bed0f000c0f8a7b31619244ebab02406a8856a4faf3f5fb1df61fbd6c30ed` (`v7.12.0`)
- **Egress allowlist proxy:** `ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029` (`v6.13`, [`docker/squid.conf`](file:///Users/ychen/projects/plan_and_execute/docker/squid.conf))
- **Private remote ingress (Phase 2):** `tailscale/tailscale@sha256:72c1e19e0aedca96b8533bbb0b4368564410ff20b17e53b804eb6c1f04a31be4` (`v1.104.7`, [`docker-compose.tailscale.yml`](file:///Users/ychen/projects/plan_and_execute/docker-compose.tailscale.yml), [`docker/tailscale/serve-config.json`](file:///Users/ychen/projects/plan_and_execute/docker/tailscale/serve-config.json))

---

## 3. Security Checklist Evidence Record (`S01–S32`)

*Rule from Section 7: Never mark an item `PASS` based on intent or documentation alone. Mark unmet/blocked controls honestly.*

- **Audit date:** `2026-12-31`
- **Owner:** Local operator (`ychen`)
- **Recorded baseline (`S27`):** `macOS 15.3.1`, Docker Desktop `4.26.1` (Engine `24.0.7`), Docker Compose `v2.23.3-desktop.2`, `Caddy v2.11.9`, `Squid 6.13`, `Python 3.10.22`, `OAuth2 Proxy v7.12.0`, `Tailscale v1.104.7`.
- **Evidence suites:** `pytest -q` (**55 passed** including [`tests/unit/test_server_security.py`](file:///Users/ychen/projects/plan_and_execute/tests/unit/test_server_security.py)) and [`scripts/verify_phase1_containers.sh`](file:///Users/ychen/projects/plan_and_execute/scripts/verify_phase1_containers.sh) (**39 passed, 2 honest residual warnings**).
- **Retest trigger:** Any change to host OS/Docker Desktop, image digests, `Caddyfile*`, `squid.conf`, `docker-compose*.yml`, `plex/server/*`, or before Phase 2 remote enablement.

| Control (Req / Inv) | Status | Verified Config & Observed Evidence / Residual Gap |
| :--- | :---: | :--- |
| **S01 — Isolation boundary** (`R1`, `I1/I6`) | **BLOCKED (untrusted agents) / PARTIAL (trusted app)** | Live-verified all 4 containers non-root (`10001`/`13`), `Privileged=false`, `CapDrop=["ALL"]`, `no-new-privileges:true`. **Gap:** Shared Docker Desktop Linux VM kernel — per-role microVMs required before untrusted agent workloads. |
| **S02 — Management authority** (`R1/R4`, `I1/I6`) | **PASS (Phase 1)** | Live-verified Caddy `admin off` (`:2019` unreachable), zero Docker socket mounts, `plex-app` denied (`401`) on `plex-broker /admin/v1/audit` using `broker_token`. |
| **S03 — Filesystem & artifacts** (`R1/R7/R8`, `I3/I6`) | **PASS (Phase 1)** | Live-verified `ReadonlyRootfs=true` on all 4 containers, write to `/app` denied, execution from `/tmp` denied (`noexec`). Unit-tested symlink escape (`403`) & path traversal (`400`). |
| **S04 — Outbound default deny** (`R2/R7`, `I1/I3`) | **PASS (Phase 1)** | Live-verified `plex-app` & `plex-broker` cannot connect directly to `1.1.1.1:443` (`internal: true` networks only). Squid allows only allowlisted Google/Notion HTTPS `:443` (`GET /api/v1/tasks/google` → `200`) and denies `example.com`, port `:80`, and plain HTTP (`403`). |
| **S05 — No lateral / infra access** (`R2`, `I1/I3`) | **PARTIAL** | Live-verified direct `169.254.169.254` blocked from `plex-app`/`plex-broker`; Squid denied `169.254.169.254`, `127.0.0.1`, `[::1]`, `10.0.0.1`, `host.docker.internal` (`403`). **Gap:** `plex-caddy` is on non-internal `caddy_ingress` for Phase 1 loopback port binding (locked to `internal: true` in Phase 2); full Linux host-firewall & DNS-rebinding tests pending dedicated host. |
| **S06 — External secret handling** (`R4`, `I6`) | **PARTIAL** | Live-verified zero server tokens in `Env` across all 4 containers, zero Google/Notion creds in `plex-app`, exact 3-file `:ro` mount in `plex-broker` (no `credentials.json`, no `notion-api-key`), zero raw tokens in `/admin/v1/audit`. **Gap:** Real personal Google OAuth tokens used (not dummy creds); static tokens without short-lived rotation. |
| **S07 — Workload identities & grants** (`R4`, `I1/I2`) | **PARTIAL** | Live-verified distinct `auth_token`, `broker_token`, `admin_token`: cross-realm tokens rejected (`401`) on both `:8443` and `:8444`. **Gap:** Static tokens rather than short-lived instance-scoped credentials/grants (`SPIRE` deferred). |
| **S08 — Runtime limits** (`R6`, `I7`) | **PASS (Phase 1)** | Live-verified Docker enforces non-zero `Memory`, `NanoCpus`, `PidsLimit` on all 4 containers; >256 KB POST rejected (`413`) at Caddy; unit-tested login sliding-window rate limiter (`429`). |
| **S09 — Supply-chain pinning** (`R1/R7`, `I1/I3`) | **PARTIAL** | Live-verified running Caddy & Squid images pinned by `@sha256` digest; Python, OAuth2 Proxy, and Tailscale (`v1.104.7`) pinned by `@sha256`; Python deps pinned in `docker/requirements.lock`. **Gap:** No `pip --require-hashes` wheel hash verification or SBOM yet. |
| **S10 — Independent audit** (`R9`, `I8/I9`) | **PASS (Phase 1)** | Live-verified `broker_audit` volume is unmounted from `plex-app`; denied (`401`) & allowed (`200`) operations recorded in JSONL and readable only on Admin Origin (`:8444`) with `admin_token`, secret-free. |
| **S11 — Recovery & cleanup** (`R5/R6/R9`, `I4/I7/I9`) | **DEFERRED** | Static Compose stack; desired-vs-observed reconciliation and generation fencing belong to Phase 3 control plane. |
| **S12–S17, S30 — Tailscale Serve, identity, leases** | **READY (awaiting host upgrade & tailnet enrollment)** | Phase 2 configs validated (`docker-compose.tailscale.yml`, `docker/Caddyfile.tailscale`, `docker/tailscale/serve-config.json`, `tailscale/policy.hujson`, `.github/workflows/tailscale-acl.yml`, `scripts/verify_phase2_tailscale.sh`); `S15` explicit `allowed_users` allowlist unit-tested (`test_proxy_user_requires_explicit_audience_allowlist`). Blocked on Docker Desktop upgrade (`S27`) + live Tailnet enrollment. |
| **S18 — Route lifecycle & kill switch** (`R3/R5/R9`, `I4/I8/I9`) | **PASS (Phase 1 kill switch) / READY (Phase 2)** | Live-verified `touch ~/.config/plex/control/KILL_SWITCH` (`:ro` mount) freezes **both** `plex-app` (`503`) and `plex-broker` (`503`) while keeping Admin Audit (`:8444`) at `200`, recovering cleanly (`200`) after removal (~1 s VirtioFS cache). |
| **S24 — Ambient host bridges** (`R1/R4/R7`, `I1/I3/I6`) | **PASS (Phase 1)** | Live-verified zero `SSH_AUTH_SOCK`, zero `/var/run/docker.sock`, zero device passthrough across all 4 containers, no host `$HOME` mount. |
| **S25 — Safe consumption of data** (`R10/R1/R7`, `I10/I3`) | **PASS (Phase 1)** | Live-verified `PUT /api/v1/days/2099-12-31` rejects `{../routines/daily}` (`400`) and blocks `{todo}` `.py` subprocess execution (`403` via `PLEX_DISABLE_PY_ROUTINES=1`) without corrupting server state (`TRANSFORM.stop_recording()` in `finally`). UI uses `textContent` only. |
| **S26 — Effective network policy** (`R2/R4/R7`, `I1/I3/I6`) | **PARTIAL** | Live-verified 8 negative Squid probes (`example.com`, `169.254.169.254`, `127.0.0.1`, `[::1]`, `10.0.0.1`, `host.docker.internal`, `:80`, plain HTTP → all `403`). **Gap:** Synthetic same-IP, redirect, DNS rebinding, and QUIC/UDP lab tests pending dedicated test host. |
| **S27 — Patched host baseline** (`R1/R4/R9`, `I1/I6/I9`) | **BLOCKED (host upgrade needed)** | Host currently runs Docker Desktop `4.26.1` (Engine `24.0.7`). Upgrade Docker Desktop to `>= 4.97.0` before activating Phase 2 remote exposure (`verify_phase2_tailscale.sh` enforces this gate). |
| **S28 — Trusted tool catalog** (`R11/R4/R7`, `I1/I2/I11`) | **DEFERRED (Phase 3)** | No autonomous agent / MCP tool execution in Plex server. |
| **S29 — Browser-origin & proxy boundary** (`R3/R10/R4`, `I2/I10`) | **PASS (Phase 1 local)** | Live-verified separate App (`:8443`, blocks `/admin/*` → `403`) & Admin (`:8444`, blocks `/api/*` → `404`) origins, spoofed identity headers stripped (`401`), bad `Host` rejected (`403`), cross-origin POST rejected (`403`), CSP/`X-Frame-Options: DENY`/`nosniff` present. Phase 2 adds HTTPS + HSTS + `Secure` cookies + zero host ports. |
| **S19–S22 — Public ingress, flow, external ops, jobs** | **DEFERRED (Phase 3)** | Funnel disabled (`AllowFunnel: false`); private-vs-public `TrustDomain` separation and scheduled jobs deferred. |
| **S23 — Operational maintenance & evidence** | **PARTIAL** | Reproducible live audit scripts (`verify_phase1_containers.sh`, `verify_phase2_tailscale.sh`) and unit tests established; periodic CI/host regression cadence pending Phase 2+. |
| **S31 — Retention, deletion & stale credentials** (`R7/R8/R9`) | **PARTIAL** | Persistent volumes inventoried (`broker_audit`, `broker_cache`, `broker_tokens`); legacy `~/.config/plex/server.env` removed. Automated volume wipe/retention policy deferred to Phase 3. |
| **S32 — Effect approvals & cascading failures** (`R11/R4/R6/R9`, `I2/I7/I8/I11`) | **PASS (Calendar push)** | Live-verified `calendar/plan` issues single-use `plan_id` + 64-char SHA-256 `digest` (`200`); altered digest rejected (`403`) with zero calendar mutation; replayed `plan_id` rejected (`409`); `TRANSFORM` exception state-leak fixed. |

---

## 4. Roadmap & Activation Commands

### Phase 1 — Hardened Local MacBook Stack *(Active Now)*
- UI: `http://127.0.0.1:8443` | Admin Audit: `http://127.0.0.1:8444/admin/v1/audit`
- Optional Google OIDC (`oauth2-proxy`):
  ```bash
  python3 scripts/init_server_secrets.py \
    --oidc-client-id "<WEB_CLIENT_ID>" \
    --oidc-client-secret-file /path/to/client_secret.txt
  PLEX_CADDYFILE=./docker/Caddyfile.oauth PLEX_TRUST_PROXY_USER=1 \
    docker compose --profile oauth --env-file ~/.config/plex/oauth.env up -d --build
  ```

### Phase 2 — Private Remote Access via First-Party Tailscale Serve *(Ready — Requires Host Upgrade + Tailnet Enrollment)*
1. Upgrade **Docker Desktop** on macOS to `>= 4.97.0` (`S27`).
2. Apply [`tailscale/policy.hujson`](file:///Users/ychen/projects/plan_and_execute/tailscale/policy.hujson) to your Tailnet (or enable GitOps via [`.github/workflows/tailscale-acl.yml`](file:///Users/ychen/projects/plan_and_execute/.github/workflows/tailscale-acl.yml)).
3. Create a **one-use, non-reusable** Tailscale auth key tagged `tag:plex-ingress` and install it:
   ```bash
   python3 scripts/init_server_secrets.py --tailscale-authkey-file /path/to/tskey.txt
   ```
4. Launch Phase 2 (zero host ports, isolated internal `caddy_ingress`, HTTPS + `Secure` cookies, Funnel disabled) and run the gate script:
   ```bash
   PLEX_TAILSCALE_HOST=plex-ingress.<your-tailnet>.ts.net \
   PLEX_OWNER_EMAIL=yukunchen113@gmail.com \
     docker compose -f docker-compose.tailscale.yml up -d --build
   PLEX_TAILSCALE_HOST=plex-ingress.<your-tailnet>.ts.net ./scripts/verify_phase2_tailscale.sh
   ```

### Phase 3 — Always-On Host & Future Agent Sandboxes *(Deferred)*
- Move stack to an always-on low-authority host.
- Evaluate Docker Sandboxes (`>= 0.55.0`) / OpenShell / E2B microVMs against `S01–S11` + `S24–S28` before running any autonomous agent workloads.
