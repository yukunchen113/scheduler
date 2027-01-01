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

- **Audit date:** `2027-01-01`
- **Owner:** Local operator (`ychen`)
- **Recorded baseline (`S27`):** `macOS 15.3.1`, Docker Desktop `4.99.0` (Engine `29.9.3`), `Caddy v2.11.9`, `Squid 6.13`, `Python 3.10.22`, `OAuth2 Proxy v7.12.0`, `Tailscale v1.104.7`.
- **Evidence suites:** `pytest -q` (**55 passed**), [`scripts/verify_phase1_containers.sh`](file:///Users/ychen/projects/plan_and_execute/scripts/verify_phase1_containers.sh) (**39 passed**), and [`scripts/verify_phase2_tailscale.sh`](file:///Users/ychen/projects/plan_and_execute/scripts/verify_phase2_tailscale.sh) (**16/16 passed live** against `plex-ingress.<your-tailnet>.ts.net`).
- **Retest trigger:** Any change to host OS/Docker Desktop, image digests, `Caddyfile*`, `squid.conf`, `docker-compose*.yml`, `plex/server/*`, or Tailnet ACL policy.

| Control (Req / Inv) | Status | Verified Config & Observed Evidence / Residual Gap |
| :--- | :---: | :--- |
| **S01 — Isolation boundary** (`R1`, `I1/I6`) | **PASS (microVM eval `sbx v0.57.0`) / PARTIAL (Plex Compose)** | Plex containers run non-root (`10001`/`13`), `CapDrop=["ALL"]`, `no-new-privileges:true` on Docker Desktop. For Phase 3 agents: live-verified `sbx v0.57.0` boots separate Linux microVM kernel (`Linux 7.0.14-sailor.15-arm64-16k`), isolated guest Docker daemon sees zero host Plex containers, and `SbxComputeProvider` enforces mountless `--skills=off` creation. **Gap:** Run hostile agents on a disposable host (not daily-driver Mac). |
| **S02 — Management authority** (`R1/R4`, `I1/I6`) | **PASS (Phase 1 & 2)** | Live-verified Caddy `admin off` (`:2019` unreachable), zero Docker socket mounts, `plex-app` denied (`401`) on `plex-broker /admin/v1/audit` using `broker_token`. |
| **S03 — Filesystem & artifacts** (`R1/R7/R8`, `I3/I6`) | **PASS (Phase 1 & 2)** | Live-verified `ReadonlyRootfs=true`, write to `/app` denied, execution from `/tmp` denied (`noexec`). Unit-tested symlink escape (`403`) & path traversal (`400`). Live-verified `sbx` mountless sandbox has zero host `$HOME` access. |
| **S04 — Outbound default deny** (`R2/R7`, `I1/I3`) | **PASS (Phase 1, 2 & 3 eval)** | Live-verified `plex-app` & `plex-broker` cannot connect directly to `1.1.1.1:443`; Squid allows only Google/Notion HTTPS `:443`. Live-verified `sbx` Locked Down (`default-deny-all`) denies `example.com` and `1.1.1.1:443`. |
| **S05 — No lateral / infra access** (`R2`, `I1/I3`) | **PARTIAL** | Live-verified direct `169.254.169.254` blocked from `plex-app`/`plex-broker`; Squid denied `169.254.169.254`, `127.0.0.1`, `[::1]`, `10.0.0.1`, `host.docker.internal` (`403`); `sbx` denied `169.254.169.254` & `host.docker.internal`; Tailscale ACL denies `tag:plex-ingress` all outbound tailnet access. **Gap:** Full Linux host-firewall & DNS-rebinding tests pending dedicated host. |
| **S06 — External secret handling** (`R4`, `I6`) | **PARTIAL** | Live-verified zero server tokens in `Env`, zero Google/Notion creds in `plex-app`, exact 3-file `:ro` mount in `plex-broker`, zero raw tokens in `/admin/v1/audit`; `sbx secret.allowPlaintextHTTP=none`. **Gap:** Real personal Google OAuth tokens used (not dummy creds); static tokens without short-lived rotation. |
| **S07 — Workload identities & grants** (`R4`, `I1/I2`) | **PARTIAL** | Live-verified distinct `auth_token`, `broker_token`, `admin_token`: cross-realm tokens rejected (`401`); Admin Origin `:8444` requires BOTH Tailscale owner identity AND `admin_token`. **Gap:** Static tokens rather than short-lived instance-scoped credentials/grants (`SPIRE` deferred). |
| **S08 — Runtime limits** (`R6`, `I7`) | **PASS (Phase 1 & 2) / PARTIAL (Phase 3)** | Live-verified Docker enforces non-zero `Memory`, `NanoCpus`, `PidsLimit`; >256 KB POST rejected (`413`) at Caddy; unit-tested login rate limiter (`429`) & atomic control-plane budgets (`I7`). **Gap:** `sbx` local guest-root resource stress test pending disposable host. |
| **S09 — Supply-chain pinning** (`R1/R7`, `I1/I3`) | **PASS (Phase 2.5)** | Live-verified running Caddy, Squid, and Tailscale (`v1.104.7`) images pinned by `@sha256` digest; Python base image pinned by `@sha256`; all 41 Python runtime packages verified with `pip --require-hashes` (`docker/requirements.lock`); `sbx v0.57.0` SHA-256 verified against GitHub release; enforced in CI (`.github/workflows/ci.yml`). |
| **S10 — Independent audit** (`R9`, `I8/I9`) | **PASS (Phase 1 & 2)** | Live-verified `broker_audit` volume is unmounted from `plex-app`; denied (`401`) & allowed (`200`) operations recorded in JSONL and readable only on Admin Origin (`:8444`) with owner identity + `admin_token`, secret-free. |
| **S11 — Recovery & cleanup** (`R5/R6/R9`, `I4/I7/I9`) | **PARTIAL (Control Plane model verified)** | Static Compose stack for Plex; Phase 3 `SecurityControlPlane` (`plex/control_plane/`) enforces quarantine + budget retention on failed teardown (`test_control_plane_invariants.py`); `sbx` eval cleans up with zero lingering sandboxes. |
| **S12, S13, S14, S15, S16, S30 — Tailscale Serve & Policy** | **PASS (Phase 2) / PARTIAL (S17/GitOps)** | Live-verified least-privilege `grants` policy applied (`tag:plex-ingress` has zero outbound access, allow-all removed, Funnel disabled); one-use `tag:plex-ingress` auth key; zero host ports on `plex-caddy` (`internal: true` `caddy_ingress`); valid Let's Encrypt HTTPS cert on `plex-ingress.<your-tailnet>.ts.net`; missing `Tailscale-User-Login` (tagged device) → `401`, external share user → `401`, bad `Host` → `403`, owner → `200`. **Gap:** Automated GitOps CI apply (needs 3 GitHub Secrets) & bounded open-stream revocation (`S17`, modeled in `InMemoryIngressGateway`). |
| **S18 — Route lifecycle & kill switch** (`R3/R5/R9`, `I4/I8/I9`) | **PASS (Phase 2)** | Live-verified `tailscale serve status --json` shows zero Funnel listeners; `touch ~/.config/plex/control/KILL_SWITCH` freezes Phase 2 App (`503`) & Broker (`503`), keeps Admin Audit (`:8444`) at `200`, recovers cleanly (`200`) on removal. |
| **S24 — Ambient host bridges** (`R1/R4/R7`, `I1/I3/I6`) | **PASS (Phase 1, 2 & 3 eval)** | Live-verified zero `SSH_AUTH_SOCK`, zero `/var/run/docker.sock`, zero device passthrough on Plex containers; `sbx v0.57.0` locked down (`ssh.agentForwardingEnabled=false`, `skills.defaultMode=off`, `browser.enabled=false`, `sandbox.fuse=false`, `clipboard.*=false`, `claude.chrome=false`) and live-verified. |
| **S25 — Safe consumption of data** (`R10/R1/R7`, `I10/I3`) | **PASS (Phase 1 & 2)** | Live-verified path traversal template rejected (`400`), `.py` routine subprocess execution blocked (`403` via `PLEX_DISABLE_PY_ROUTINES=1`), `TRANSFORM.stop_recording()` in `finally`. UI uses `textContent` only. |
| **S26 — Effective network policy** (`R2/R4/R7`, `I1/I3/I6`) | **PARTIAL** | Live-verified 8 negative Squid probes + 4 `sbx` Locked Down probes (`default-deny-all`). **Gap:** Synthetic same-IP, redirect, DNS rebinding, and QUIC/UDP lab tests pending dedicated test host. |
| **S27 — Patched host baseline** (`R1/R4/R9`, `I1/I6/I9`) | **PASS (Phase 2 & 3 CLI)** | Host upgraded to Docker Desktop `4.99.0` (Engine `29.9.3`, `>= 4.97.0`), Tailscale `v1.104.7` (`>= 1.102.3`), and `sbx v0.57.0` (`>= 0.55.0`), all verified live. |
| **S28 — Trusted tool catalog** (`R11/R4/R7`, `I1/I2/I11`) | **PARTIAL (Control Plane verified)** | No autonomous agent in Plex server; Phase 3 `SecurityControlPlane` enforces operator-registered `ExternalService` catalog + pinned allowed operations (`test_control_plane_invariants.py`). |
| **S29 — Browser-origin & proxy boundary** (`R3/R10/R4`, `I2/I10`) | **PASS (Phase 2)** | Live-verified separate HTTPS App (`:443`, blocks `/admin/*` → `403`) & Admin (`:8444`, requires owner + `admin_token`) origins, zero host ports, HSTS + `PLEX_REQUIRE_HTTPS=1` (`Secure` cookies), spoofed headers stripped, bad `Host` → `403`, cross-origin POST → `403`, CSP/`X-Frame-Options: DENY`/`nosniff`. |
| **S19–S22 — Public ingress, flow, external ops, jobs** | **PARTIAL (Control Plane verified)** | Funnel disabled (`AllowFunnel: false`); Phase 3 `SecurityControlPlane` enforces private-domain public-exposure denial & exact-digest declassification transfers (`I3`/`I11`). |
| **S23 — Operational maintenance & evidence** | **PASS (Phase 2.5)** | GitHub Actions CI (`.github/workflows/ci.yml`) runs `pytest`, `--require-hashes`, `@sha256` pinning, Funnel-off, `caddy validate`, `docker compose config`, and `bash -n` on every PR/push; live host audits in `scripts/verify_phase*.sh`. |
| **S31 — Retention, deletion & stale credentials** (`R7/R8/R9`) | **PARTIAL** | Persistent volumes inventoried (`tailscale_state`, `broker_audit`, `broker_cache`, `broker_tokens`); legacy `~/.config/plex/server.env` removed. Automated volume wipe/retention policy deferred to Phase 3 host. |
| **S32 — Effect approvals & cascading failures** (`R11/R4/R6/R9`, `I2/I7/I8/I11`) | **PASS (Calendar push + Control Plane)** | Live-verified `calendar/plan` issues single-use `plan_id` + 64-char SHA-256 `digest` (`200`); altered digest rejected (`403`) with zero calendar mutation; replayed `plan_id` rejected (`409`); `TRANSFORM` exception state-leak fixed; `SecurityControlPlane` enforces `I11` operator-only exact-digest approvals. |

---

## 4. Roadmap & Activation Commands

### Phase 1 — Hardened Local MacBook Stack
- Run `./scripts/setup_self_hosted.sh --phase1` (or `--oauth` for Google OIDC).

### Phase 2 — Private Remote Access via First-Party Tailscale Serve *(Active Now)*
- Full click-by-click walkthrough: [`docs/self_hosted_setup.md`](./self_hosted_setup.md)
- One-stop script: `./scripts/setup_self_hosted.sh --phase2`

### Phase 3 — Always-On Host & MicroVM Agent Sandboxes *(Foundation Built — Awaiting Disposable MicroVM Host)*
- Control plane domain, provider protocols & `I1–I11` falsification tests: [`plex/control_plane/`](../plex/control_plane/) + [`tests/unit/test_control_plane_invariants.py`](../tests/unit/test_control_plane_invariants.py).
- MicroVM evaluation dossier & live `sbx >= 0.55.0` gate harness: [`docs/phase3_sandbox_evaluation.md`](./phase3_sandbox_evaluation.md) + [`scripts/evaluate_phase3_sandbox.sh`](../scripts/evaluate_phase3_sandbox.sh).
