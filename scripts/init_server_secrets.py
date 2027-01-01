#!/usr/bin/env python3
"""Generate Phase 1 file-based server secrets outside the repository (S06).

Creates ~/.config/plex/server-secrets/ (mode 0700) with individual secret files
so no raw secret values are passed via Docker environment variables.
"""

import argparse
import base64
import os
import secrets
from pathlib import Path


def _write_secret(path: Path, value: str, *, force: bool) -> None:
    if path.exists() and not force:
        return
    if path.exists():
        os.chmod(path, 0o600)
    path.write_text(value + "\n", encoding="utf-8")
    # Parent directory is 0700 (owner-only on host); 0444 allows non-root container UID 10001 read-only access via bind mount.
    os.chmod(path, 0o444)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Initialize file-based Plex server secrets"
    )
    parser.add_argument(
        "--dir",
        default=os.path.expanduser("~/.config/plex/server-secrets"),
        help="Directory for secret files (default: ~/.config/plex/server-secrets)",
    )
    parser.add_argument(
        "--email",
        default="yukunchen113@gmail.com",
        help="Allowed email for OAuth2 Proxy allowlist",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rotate all existing secret files",
    )
    parser.add_argument(
        "--oidc-client-id",
        default="",
        help="Optional Google Web OAuth Client ID (written to ~/.config/plex/oauth.env)",
    )
    parser.add_argument(
        "--oidc-client-secret-file",
        default="",
        help="Optional path to file containing Google Web OAuth Client Secret",
    )
    parser.add_argument(
        "--tailscale-authkey-file",
        default="",
        help="Optional path to file containing one-use tag:plex-ingress Tailscale auth key",
    )
    args = parser.parse_args()

    out_dir = Path(args.dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    _write_secret(out_dir / "auth_token", secrets.token_urlsafe(32), force=args.force)
    _write_secret(out_dir / "admin_token", secrets.token_urlsafe(32), force=args.force)
    _write_secret(
        out_dir / "session_secret", secrets.token_urlsafe(32), force=args.force
    )
    _write_secret(out_dir / "broker_token", secrets.token_urlsafe(32), force=args.force)
    # OAuth2 Proxy requires a 32-byte URL-safe base64 cookie secret
    _write_secret(
        out_dir / "oauth2_cookie_secret",
        base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
        force=args.force,
    )
    _write_secret(
        out_dir / "oidc_allowed_emails", args.email.strip().lower(), force=args.force
    )

    if args.oidc_client_id:
        oauth_env = out_dir.parent / "oauth.env"
        oauth_env.write_text(
            f"PLEX_OIDC_CLIENT_ID={args.oidc_client_id.strip()}\n", encoding="utf-8"
        )
        os.chmod(oauth_env, 0o600)
        print(f"Wrote Google OIDC client ID to {oauth_env}")

    if args.oidc_client_secret_file:
        val = (
            Path(args.oidc_client_secret_file)
            .expanduser()
            .read_text(encoding="utf-8")
            .strip()
        )
        _write_secret(out_dir / "oidc_client_secret", val, force=True)
        print(f"Installed oidc_client_secret into {out_dir}")

    if args.tailscale_authkey_file:
        val = (
            Path(args.tailscale_authkey_file)
            .expanduser()
            .read_text(encoding="utf-8")
            .strip()
        )
        _write_secret(out_dir / "tailscale_authkey", val, force=True)
        print(f"Installed tailscale_authkey into {out_dir}")

    control_dir = out_dir.parent / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(control_dir, 0o755)

    print(f"Initialized 0700 secret directory: {out_dir}")
    print(
        f"Initialized operator kill-switch directory: {control_dir} (touch KILL_SWITCH to freeze)"
    )
    print(
        "Files: auth_token, admin_token, session_secret, broker_token, oauth2_cookie_secret, oidc_allowed_emails"
    )
    print("\nStart the hardened stack:")
    print("  docker compose up -d --build")
    print("\nVerify security controls live:")
    print("  ./scripts/verify_phase1_containers.sh")


if __name__ == "__main__":
    main()
