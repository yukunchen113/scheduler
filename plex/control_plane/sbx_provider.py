"""Trusted Docker Sandboxes (`sbx`) ComputeProvider adapter (Section 6 / S01 / S24 / S27).

Consumes ONLY controller-generated `AuthorizedWorkloadSpec` — never accepts raw CLI
flags, host mounts, SSH forwarding, or caller-supplied sandbox names.

Enforces pre-flight security gates before provisioning any microVM:
  1. `sbx` CLI version >= 0.55.0 (S27)
  2. `ssh.agentForwardingEnabled == false` (S24)
  3. `skills.defaultMode == off` (S24)
  4. `browser.enabled == false` (S24)
  5. Always passes `--skills=off` and ZERO host workspace path (strictly mountless, S03)
"""

from __future__ import annotations

import re
import subprocess
from typing import Callable, Sequence

from plex.control_plane.models import (
    AuthorizedWorkloadSpec,
    ResolvedService,
    RuntimeBinding,
)

MIN_SBX_VERSION = (0, 55, 0)
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _parse_semver(raw: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


class SbxComputeProvider:
    """Hardened Docker Sandboxes (`sbx`) adapter implementing `ComputeProvider`."""

    def __init__(
        self,
        *,
        sbx_bin: str = "sbx",
        template: str = "shell",
        runner: CommandRunner = _default_runner,
    ):
        if not SAFE_ID_RE.match(template):
            raise ValueError(f"Unsafe sbx template identifier: {template!r}")
        self._sbx = sbx_bin
        self._template = template
        self._runner = runner
        self._active_generations: dict[str, tuple[str, int]] = {}

    def verify_host_posture(self) -> tuple[int, int, int]:
        """Fail closed unless sbx >= 0.55.0 and ambient host bridges are disabled (S24/S27)."""
        ver_res = self._runner([self._sbx, "version"])
        if ver_res.returncode != 0:
            raise RuntimeError(f"sbx CLI unavailable: {ver_res.stderr.strip()}")
        ver = _parse_semver(ver_res.stdout + " " + ver_res.stderr)
        if ver < MIN_SBX_VERSION:
            raise RuntimeError(
                f"S27 gate failed: sbx version {ver} < {MIN_SBX_VERSION}."
            )

        required_settings = {
            "ssh.agentForwardingEnabled": "false",
            "skills.defaultMode": "off",
            "browser.enabled": "false",
            "kit.requireSignature": "true",
            "kit.allowLocalKits": "false",
        }
        for key, expected in required_settings.items():
            res = self._runner([self._sbx, "settings", "get", key])
            actual = res.stdout.strip().lower()
            if res.returncode != 0 or actual != expected:
                raise RuntimeError(
                    f"S24 gate failed: sbx setting '{key}' is '{actual}', expected '{expected}'."
                )
        return ver

    def _sandbox_name(self, workload_id: str, generation: int) -> str:
        name = f"plex-{workload_id}-g{generation}"
        if not SAFE_ID_RE.match(name):
            raise ValueError(f"Invalid sandbox name: {name!r}")
        return name

    def provision(self, spec: AuthorizedWorkloadSpec) -> RuntimeBinding:
        self.verify_host_posture()
        sbx_name = self._sandbox_name(spec.workload_id, spec.generation)
        # Strictly mountless (no host workspace path argument) and --skills=off (S03/S24)
        cmd = [self._sbx, "create", "--name", sbx_name, "--skills=off", self._template]
        res = self._runner(cmd)
        if res.returncode != 0:
            raise RuntimeError(f"sbx create failed: {res.stderr.strip()}")
        self._active_generations[sbx_name] = (spec.workload_id, spec.generation)
        return RuntimeBinding(
            provider_runtime_id=sbx_name,
            workload_id=spec.workload_id,
            generation=spec.generation,
            internal_ip="127.0.0.1",  # Loopback-only host forwarding mediated by adapter (R2/R3)
        )

    def inspect(self, binding: RuntimeBinding) -> bool:
        expected = self._active_generations.get(binding.provider_runtime_id)
        if expected != (binding.workload_id, binding.generation):
            return False
        res = self._runner([self._sbx, "inspect", binding.provider_runtime_id])
        return res.returncode == 0

    def resolve_service(
        self, binding: RuntimeBinding, service_id: str, port: int
    ) -> ResolvedService:
        if not self.inspect(binding):
            raise RuntimeError(
                "Sandbox runtime is not active or generation mismatched."
            )
        if not (1024 <= port <= 65535):
            raise ValueError("Service port must be in [1024, 65535].")
        return ResolvedService(
            service_id=service_id,
            workload_id=binding.workload_id,
            generation=binding.generation,
            internal_ip=binding.internal_ip,
            port=port,
        )

    def destroy(self, binding: RuntimeBinding) -> None:
        res = self._runner([self._sbx, "rm", "-f", binding.provider_runtime_id])
        if res.returncode != 0:
            raise RuntimeError(f"sbx rm failed: {res.stderr.strip()}")
        self._active_generations.pop(binding.provider_runtime_id, None)
