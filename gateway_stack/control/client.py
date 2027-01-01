"""Zero-dependency client SDK & CLI for the Standalone Security Platform API.

Usage as Python SDK:
    from gateway_stack.control.client import PlatformClient
    client = PlatformClient("https://plex-ingress.<tailnet>.ts.net:8444", admin_token)
    client.register_app("plex", "http://plex-app:8081", ["you@example.com"], is_default=True)
    client.list_apps()
    client.revoke_app("plex")

Usage as CLI:
    python3 -m gateway_stack.control.client --url http://127.0.0.1:8444 --token-file ~/.config/plex/server-secrets/admin_token list
    python3 -m gateway_stack.control.client --url http://127.0.0.1:8444 --token-file ~/.config/plex/server-secrets/admin_token register plex http://plex-app:8081 you@example.com --default
    python3 -m gateway_stack.control.client --url http://127.0.0.1:8444 --token-file ~/.config/plex/server-secrets/admin_token revoke plex
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional


class PlatformClient:
    """Tiny typed client for registering, inspecting, and revoking apps on the Security Platform."""

    def __init__(self, base_url: str, admin_token: str, *, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.admin_token = admin_token.strip()
        self.timeout = timeout

    def _req(
        self, method: str, path: str, payload: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {self.admin_token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Platform API HTTP {err.code}: {body}") from err

    def health(self) -> dict[str, Any]:
        return self._req("GET", "/v1/health")

    def list_apps(self) -> list[dict[str, Any]]:
        return self._req("GET", "/v1/apps").get("apps", [])

    def register_app(
        self,
        app_id: str,
        upstream: str,
        audience: list[str],
        *,
        ttl_seconds: int = 86400,
        is_default: bool = False,
        realm: str = "app",
        grpc_upstream: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "app_id": app_id,
            "upstream": upstream,
            "audience": audience,
            "ttl_seconds": ttl_seconds,
            "is_default": is_default,
            "realm": realm,
        }
        if grpc_upstream:
            body["grpc_upstream"] = grpc_upstream
        return self._req("POST", "/v1/apps", body)

    def revoke_app(self, app_id: str) -> dict[str, Any]:
        return self._req("DELETE", f"/v1/apps/{app_id}")

    def audit(self) -> list[dict[str, Any]]:
        return self._req("GET", "/v1/audit").get("events", [])


def main() -> None:
    parser = argparse.ArgumentParser(description="Security Platform CLI")
    parser.add_argument(
        "--url", required=True, help="Platform Admin API URL (e.g. https://...:8444)"
    )
    parser.add_argument(
        "--token-file", required=True, help="Path to platform admin_token file"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("list")
    sub.add_parser("audit")

    reg = sub.add_parser("register")
    reg.add_argument("app_id")
    reg.add_argument("upstream")
    reg.add_argument("audience", nargs="+")
    reg.add_argument("--ttl", type=int, default=86400)
    reg.add_argument("--default", action="store_true")
    reg.add_argument("--realm", choices=["app", "admin"], default="app")
    reg.add_argument(
        "--grpc-upstream",
        default=None,
        help="Optional gRPC upstream (e.g. http://plex-app:50051)",
    )

    rev = sub.add_parser("revoke")
    rev.add_argument("app_id")

    args = parser.parse_args()
    token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
    client = PlatformClient(args.url, token)

    if args.cmd == "health":
        out = client.health()
    elif args.cmd == "list":
        out = client.list_apps()
    elif args.cmd == "audit":
        out = client.audit()
    elif args.cmd == "register":
        out = client.register_app(
            args.app_id,
            args.upstream,
            args.audience,
            ttl_seconds=args.ttl,
            is_default=args.default,
            realm=args.realm,
            grpc_upstream=args.grpc_upstream,
        )
    else:
        out = client.revoke_app(args.app_id)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
