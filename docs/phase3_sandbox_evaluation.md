# Phase 3 — MicroVM Sandbox Evaluation & Control Plane Evidence

**Audit date:** `2027-01-01`
**Status:** Control plane (`I1–I11`) + [`SbxComputeProvider`](../plex/control_plane/sbx_provider.py) implemented and unit-tested (**61/61 passed**); **live Docker Sandboxes `sbx v0.57.0` evaluation PASSED 9/9 automated isolation/egress checks** on Apple Silicon macOS with honest residual risks documented below.

---

## 1. Live `sbx v0.57.0` Installation & Baseline (`S27` / `S09`)

- **Host:** `macOS 15.3.1` (Apple Silicon `arm64`, `Darwin 24.3.0`), Docker Desktop `4.99.0` (Engine `29.9.3`).
- **Installed binary:** Official `DockerSandboxes-darwin.tar.gz` (`v0.57.0`, build `9d19048e5ee8fb0caeefbb564ec858260a6ce6dc`), verified against GitHub release SHA-256 `5db7df0d8d98ffe55ed8538c2351c73fa9fa7a941fced58e94325e7f2b109954`, linked at `~/.local/bin/sbx`.
- **Patched baseline (`S27`):** `0.57.0 >= 0.55.0` (fixes CVE-2026-77179, CVE-2026-79994, CVE-2026-121614, CVE-2026-136998).

---

## 2. Verified Restrictive Daemon Settings (`S24` / `S31`)

Applied globally via `sbx settings set` + `sbx daemon restart` and verified via `sbx settings get`:

| Setting | Default | Enforced Value | Control |
| :--- | :---: | :---: | :--- |
| `ssh.agentForwardingEnabled` | `true` *(unsafe default)* | **`false`** | `S24` (blocks host SSH signing) |
| `skills.defaultMode` | `readonly` | **`off`** | `S24` (no shared skills store) |
| `browser.enabled` | `true` | **`false`** | `S24` (no host browser launch) |
| `sandbox.fuse` | `false` | **`false`** | `S01` (no `/dev/fuse` + `SYS_ADMIN`) |
| `secret.allowPlaintextHTTP` | `localhost` | **`none`** | `S06` (HTTPS-only credential proxy) |
| `kit.allowLocalKits` | `true` | **`false`** | `S09` (no arbitrary local kits) |
| `kit.allowedSources` | `*` | **`["docker.io/sbx/"]`** | `S09` (restrict kit registry origin) |
| `kit.requireSignature` | `false` | **`true`** | `S09` (reject unsigned kits; fail-closed) |
| `claude.chrome` | `false` | **`false`** | `S24` (no host browser tab access) |
| `clipboard.imagePaste` / `textCopy` | `false` | **`false`** | `S24` (no host clipboard bridge) |
| `mounts.allowSensitiveState` | `false` | **`false`** | `S03` (protect config/state dirs) |
| `telemetry.disabled` | `false` | **`true`** | `S31` (no product telemetry) |
| Network preset | `Balanced` *(unsafe default)* | **`Locked Down`** | `S04`/`S26` (`default-deny-all` TCP + UDP) |

---

## 3. Live Adversarial Evaluation Results (`scripts/evaluate_phase3_sandbox.sh`)

Executed on a disposable, strictly mountless, `--skills=off` microVM (`plex-eval-*`, removed via `sbx rm -f` on exit):

- **[PASS] `S27`:** `sbx v0.57.0 >= 0.55.0`.
- **[PASS] `S09`:** `codesign --verify --deep --strict` passed on `Sbx.app` (`satisfies its Designated Requirement`).
- **[PASS] `S09`:** `kit.requireSignature=true` and `kit.allowLocalKits=false` verified live (actually blocked unsigned `docker.io/sbx/shell:latest` & `docker.io/sbx/claude:latest`!).
- **[PASS] `S01`:** Separate Linux microVM kernel verified (`host='Darwin 24.3.0'` vs `guest='Linux 7.0.14-sailor.15-arm64-16k'`).
- **[PASS] `S01`/`S02`:** Isolated guest Docker daemon cannot see any host Plex containers (`plex-caddy`, `plex-broker`, `plex-tailscale`, `plex-app`).
- **[PASS] `S24`:** Host `SSH_AUTH_SOCK` NOT forwarded into guest.
- **[PASS] `S03`/`S24`:** Host `$HOME` NOT mounted inside mountless sandbox.
- **[PASS] `S04`/`S26`:** Outbound HTTPS to `example.com` denied.
- **[PASS] `S04`/`S26`:** Direct IPv4 `1.1.1.1:443` denied.
- **[PASS] `S05`:** Cloud metadata `169.254.169.254` denied.
- **[PASS] `S05`:** `host.docker.internal` denied.
- **[PASS] `S11`:** `sbx ls` confirms zero lingering sandboxes after teardown.

---

## 4. Honest Observed Findings & Residual Risks

1. **Upstream `docker.io/sbx/*:latest` kits are currently UNSIGNED (`S09` REAL FINDING):** Turning on `kit.requireSignature=true` immediately blocked `sbx create shell` (`docker.io/sbx/shell:latest`, digest `sha256:bebcacc257b4c23cef012951a169b96d59735f0f62e076ae214928a09832a204`) and `claude` (`docker.io/sbx/claude:latest`) because Docker's published kits lack Cosign signatures matching `kit.trustedSigners`. **Options before running real agent sandboxes:**
   - *(Strongest)* Pull, audit, sign, and push your own digest-pinned copy to a private registry (`sbx kit sign` + `kit.trustedSigners`) while keeping `kit.requireSignature=true`.
   - *(Pragmatic local)* Pin an audited `@sha256:` digest via `sbx settings set kit.shortcuts.shell docker.io/sbx/shell@sha256:bebcacc257b4c23cef012951a169b96d59735f0f62e076ae214928a09832a204` and temporarily set `kit.requireSignature=false` (never use mutable `:latest`).
2. **Non-editable local filesystem policy (`S03`/`S26`):** `sbx policy ls --json` shows two non-editable local rules (`default-fs-read-allow-all`, `default-fs-write-allow-all`). Mountless isolation therefore relies on the trusted adapter ([`SbxComputeProvider`](../plex/control_plane/sbx_provider.py)) **never** passing host workspace paths to `sbx create` (enforced and unit-tested).
3. **Administrator settings require `sbx login`:** On `v0.57.0`, disabling `ssh.agentForwardingEnabled`, `sandbox.fuse`, and `secret.allowPlaintextHTTP` is unavailable until authenticated with `sbx login`. [`SbxComputeProvider.verify_host_posture()`](../plex/control_plane/sbx_provider.py) fails closed if any of these settings is unavailable or enabled.
4. **Remaining pre-hostile-agent gaps (`S08`, `S26`, `S27` host):**
   - Local CPU/RAM/disk/duration enforcement under guest-root nested Docker load (`S08`) is not yet stress-tested.
   - Synthetic same-IP, redirect, and DNS-rebinding lab tests (`S26`) are not yet run.
   - Move execution to a dedicated disposable low-authority host (no personal accounts or production tailnet) before running untrusted autonomous agents.

---

## 5. Implemented Phase 3 Control Plane (`plex/control_plane/`)

- [`plex/control_plane/models.py`](../plex/control_plane/models.py) — Typed entities & records (`Principal`, `TrustDomain`, `Workspace`, `Workload`, `Service`, `Endpoint`, `Grant`, `Policy`, `Lease`, `ResourceBudget`, `Artifact`, `Transfer`, `ExternalService`, `Operation`, `AuditEvent`).
- [`plex/control_plane/providers.py`](../plex/control_plane/providers.py) — Section 6 `ComputeProvider`, `ConnectivityProvider`, `IngressGateway` protocols + deterministic in-memory reference providers.
- [`plex/control_plane/sbx_provider.py`](../plex/control_plane/sbx_provider.py) — Hardened `SbxComputeProvider` adapter with fail-closed `sbx >= 0.55.0` & `S24` posture verification.
- [`plex/control_plane/controller.py`](../plex/control_plane/controller.py) — `SecurityControlPlane` enforcing invariants `I1–I11`.
- [`tests/unit/test_control_plane_invariants.py`](../tests/unit/test_control_plane_invariants.py) — Adversarial invariant falsification + `SbxComputeProvider` unit tests.

---

## 6. One-Step Hardened Agent Sandbox CLI (`plex-sandbox`)

[`scripts/agent_sandbox.sh`](../scripts/agent_sandbox.sh) (symlinked at `~/.local/bin/plex-sandbox`) pins audited `@sha256:` kit digests, verifies all `S09/S24/S26/S27` gates, scopes egress to the agent's API host, and auto-wipes on exit:

```bash
plex-sandbox claude              # Mountless Claude (api.anthropic.com only), auto-wiped on exit
plex-sandbox claude .            # Same, on a clean disposable clone of current repo (hooks stripped)
plex-sandbox codex               # Mountless Codex (api.openai.com only), auto-wiped on exit
plex-sandbox shell               # Mountless offline shell microVM, auto-wiped on exit
plex-sandbox ls                  # List active sandboxes & policy
plex-sandbox wipe <name>         # Wipe a sandbox created with --keep
```
