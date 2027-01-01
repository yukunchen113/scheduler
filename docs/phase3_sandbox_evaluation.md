# Phase 3 — MicroVM Sandbox Evaluation & Control Plane Foundation

**Status:** Control-plane domain/invariant foundation implemented and verified (`I1–I11`); live microVM runtime evaluation **BLOCKED** pending installation of `sbx` (`>= 0.55.0`) or `OpenShell` / `E2B` on a disposable low-authority host.

---

## 1. Live Host Discovery (`2027-01-01`, macOS 15.3.1 / Apple Silicon)

- **Docker Desktop:** `4.99.0` (Engine `29.9.3`, Compose `v5.7.0`).
- **`docker sandbox` plugin:** Deprecated and removed in Docker Desktop `4.99.0` (*"Please migrate to Docker Sandboxes"*).
- **Standalone `sbx` CLI (Docker Sandboxes):** Not installed on this MacBook (`brew` is also not installed).
- **`openshell` CLI:** Not installed.
- **Security stance (Section 6E):** Do **not** run untrusted autonomous agents on a daily-driver MacBook holding personal browser sessions, credentials, or production tailnet access. Run the live Phase 3 sandbox evaluation on a **disposable low-authority compute host** (e.g., dedicated Ubuntu 24.04+ KVM machine or disposable Apple Silicon Mac) with dummy credentials only.

---

## 2. Implemented Phase 3 Control Plane & Invariant Verification (`I1–I11`)

Implemented in [`plex/control_plane/`](../plex/control_plane/) strictly separating intent from enforcement (Sections 2, 3, 5, 6, 7):

- [`plex/control_plane/models.py`](../plex/control_plane/models.py) — Typed entities (`Principal`, `TrustDomain`, `Workspace`, `Workload`, `Service`, `Endpoint`, `Grant`, `Policy`, `Lease`, `ResourceBudget`, `Artifact`, `Transfer`, `ExternalService`, `Operation`, `AuditEvent`, `AuthorizedWorkloadSpec`, `RuntimeBinding`, `ResolvedService`).
- [`plex/control_plane/providers.py`](../plex/control_plane/providers.py) — Privileged provider protocols (`ComputeProvider`, `ConnectivityProvider`, `IngressGateway`) + deterministic in-memory providers simulating IP reuse, generation fencing, independent gateway lease/stream termination, and teardown failures.
- [`plex/control_plane/controller.py`](../plex/control_plane/controller.py) — `SecurityControlPlane` enforcing operator-only policy/grants, atomic budget reservation & quarantine on failed teardown, private-domain public-exposure denial, exact-digest cross-domain transfers, separate browser origins, pinned external tool catalog, and single-use exact-digest high-impact approvals.
- [`tests/unit/test_control_plane_invariants.py`](../tests/unit/test_control_plane_invariants.py) — Adversarial falsification suite testing all 11 invariants (`I1–I11`).

---

## 3. MicroVM Provider Evaluation Matrix & Next Steps

| Candidate | Minimum Patched Version | Adoption Blockers to Test Live (`scripts/evaluate_phase3_sandbox.sh`) |
| :--- | :---: | :--- |
| **Docker Sandboxes (`sbx`)** *(1st choice)* | `>= 0.55.0` | (1) Disable default host SSH agent forwarding in daemon settings (`S24`); (2) enforce mountless default + `--skills=off` (`S03`/`S24`); (3) inspect `sbx policy ls` & verify exact egress isolation beyond hostname limits (`S04`/`S26`); (4) verify local CPU/RAM/disk/duration limits under guest-root Docker load (`S08`); (5) separate app runtime boundary without guest Docker socket (`S01`). |
| **OpenShell** *(2nd choice)* | Current patched CNCF release | Test VM runtime vs Docker driver, default-deny filesystem/binary/L7 credential policy, hot-reload/rollback resistance under guest root. |
| **E2B Runtime (Firecracker)** *(3rd choice)* | Patched Firecracker + KVM host | Disable default internet & unauthenticated public URLs; enforce Firecracker jailer hardening & per-domain snapshots (`S01`/`S20`). |

### Running the Live Sandbox Gate Harness (On a Disposable Host)

1. Install Docker Sandboxes (`sbx >= 0.55.0`):
   - **macOS (Apple Silicon + Homebrew):** `brew trust docker/tap && brew install docker/tap/sbx`
   - **Ubuntu 24.04+ (KVM):** `curl -fsSL https://get.docker.com | sudo REPO_ONLY=1 sh && sudo apt install docker-sbx`
2. Disable host SSH agent forwarding and shared skills globally in `sbx` daemon settings (`S24`).
3. Run the adversarial gate harness:
   ```bash
   ./scripts/evaluate_phase3_sandbox.sh
   ```
4. Only after `S01–S11` and `S24–S28` pass with captured evidence on the pinned host/version should a real `SbxComputeProvider` adapter be wired behind `ComputeProvider`.
