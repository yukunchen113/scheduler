"""Self-hosted, trust-boundary-separated Plex server components.

Upstream infrastructure owns ingress, OIDC, and egress filtering:
- Caddy (`caddy:2-alpine@sha256:...`)           : Trusted ingress, Host allowlist, CSP, separate App/Admin origins
- OAuth2 Proxy (`oauth2-proxy:v7.12.0@sha256:...`) : Full OIDC discovery, JWKS verification, PKCE, encrypted cookies
- Squid (`ubuntu/squid@sha256:...`)             : Deny-by-default egress allowlist + private-IP denial

Plex-specific services:
- plex.server.app    : Credential-free UI + schedule engine (no internet egress, scoped to daily/)
- plex.server.broker : Isolated credential broker with two-step digest approval (S32) and admin audit origin
"""
