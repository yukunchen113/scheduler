# Self-Hosted Plex UI — Setup & Tailscale Walkthrough

This guide walks through setting up the hardened containerized Plex UI from scratch—either **locally on your MacBook (Phase 1)** or **privately from your phone/other devices over HTTPS via Tailscale Serve (Phase 2)**.

For the architecture, threat model, and `S01–S32` security evidence record, see [`docs/self_hosted_ui_plan.md`](./self_hosted_ui_plan.md).

---

## Quick Start (One-Stop Script)

From the repository root (`plan_and_execute`):

```bash
./scripts/setup_self_hosted.sh
```

Or invoke a specific mode directly:

| Command | Mode | Access |
| :--- | :--- | :--- |
| `./scripts/setup_self_hosted.sh --phase1` | Local MacBook loopback | `http://127.0.0.1:8443` |
| `./scripts/setup_self_hosted.sh --oauth` | Local + Google OIDC (`oauth2-proxy`) | `http://127.0.0.1:8443` |
| `./scripts/setup_self_hosted.sh --phase2` | Private remote HTTPS via Tailscale Serve | `https://plex-ingress.<your-tailnet>.ts.net` |

All secrets are stored strictly outside the repository in `~/.config/plex/server-secrets/` (`0700` host directory) and never passed as Docker environment variables or committed to Git.

---

## Prerequisites

1. **Docker Desktop** running on macOS (or Docker Engine on Linux):
   - **Phase 2 requires Docker Desktop `>= 4.97.0`** (`S27` patched baseline). The setup and verification scripts fail closed if an older version is detected.
2. **Existing Plex CLI config** (only needed for Google Calendar / Google Tasks sync):
   - `~/.config/plex/config.json` (created by `plex setup`)
   - `~/.credentials/token.json` & `~/.credentials/token.pickle` (created by `plex --authenticate`)
   - `plex-broker` mounts **only** those 3 exact files `:ro` (never `credentials.json` or Notion keys) and refreshes tokens into an isolated `broker_tokens` volume.

---

## Phase 2 Walkthrough: Private Remote Access via Tailscale Serve

Phase 2 runs a dedicated, digest-pinned first-party `tailscale/tailscale` container (`TS_USERSPACE=true`, `read_only: true`, `cap_drop: [ALL]`) connected to `plex-caddy` over an `internal: true` network with **zero host ports published** and **Funnel explicitly disabled**.

### Step 1 — Enable MagicDNS & HTTPS Certificates
1. Sign into the [Tailscale Admin Console](https://console.tailscale.com/admin) and open **DNS** (`https://console.tailscale.com/admin/dns`).
2. Confirm **MagicDNS** is enabled and copy your **Tailnet DNS name** shown at the top (looks like `tailXXXXX.ts.net`).
3. Scroll down to **HTTPS Certificates** and click **Enable HTTPS**.
   *(Tailscale Serve uses this to automatically provision a Let's Encrypt TLS certificate via DNS-01 without opening public ports.)*

### Step 2 — Replace the Default Allow-All Policy (`S12` / `S30`)
New tailnets start with an allow-all rule (`*` → `*`). Remove it and switch to least-privilege `grants`:

1. Open **Access Controls → JSON editor** (`https://console.tailscale.com/admin/acls/file`).
2. Copy [`tailscale/policy.hujson`](../tailscale/policy.hujson) into the editor.
3. Update the email address in `grants` and `tests` to your exact Tailscale login email.
4. Click **Save**. Tailscale automatically executes the built-in `"tests"` block before applying:
   - Your personal devices can reach **only** TCP `443` (App) and `8444` (Admin) on `tag:plex-ingress`.
   - `tag:plex-ingress` has **zero** outbound lateral access back to your devices.
   - Any other user or external share is denied by default.
   - Funnel `nodeAttrs`, Tailscale SSH, exit nodes, and subnet routes are absent/disabled.
5. *(Optional)* Verify in **Preview Rules** → `tag:plex-ingress` that it displays: `tag:plex-ingress cannot access any ports on the network.`
6. *(Optional GitOps CI — `S12`/`S13`)* To manage policy via Pull Requests automatically:
   - In Tailscale Admin → **Settings → Trust credentials** (OAuth clients), create an OAuth client with **ONLY** the `policy_file:write` scope (never grant device/key write scopes to the CI client).
   - In GitHub → **Settings → Secrets and variables → Actions**, add:
     - `TS_OAUTH_CLIENT_ID`
     - `TS_OAUTH_CLIENT_SECRET`
     - `TS_TAILNET` (your tailnet organization/domain shown under **Settings → General**)
   - Protect your `main` branch so PRs run `action: test` via [`.github/workflows/tailscale-acl.yml`](../.github/workflows/tailscale-acl.yml) and only reviewed merges apply changes.

### Step 3 — Generate a One-Use, Tag-Scoped Auth Key (`S13`)
1. Open **Settings → Keys** (`https://console.tailscale.com/admin/settings/keys`).
2. Click **Generate auth key...** and set:
   - **Description:** `plex-ingress-phase2`
   - **Reusable:** **OFF** (one-use only)
   - **Ephemeral:** **OFF** (node identity persists in the `tailscale_state` Docker volume across restarts)
   - **Expiration:** `1 day`
   - **Tags:** **ON** → select **`tag:plex-ingress`** *(appears after Step 2 is saved)*
3. Click **Generate key** and copy the `tskey-auth-...` string.

### Step 4 — Run the One-Stop Phase 2 Launcher
From the `plan_and_execute` repository directory:

```bash
./scripts/setup_self_hosted.sh --phase2
```

When prompted:
1. Enter your **Tailscale login email**.
2. Enter your **Tailnet DNS name** (`tailXXXXX.ts.net`).
3. Keep the default node hostname (`plex-ingress`).
4. Paste the one-use `tskey-auth-...` key (input is hidden and written directly to `~/.config/plex/server-secrets/tailscale_authkey` inside the `0700` directory).

The script will:
- Stop any Phase 1 loopback containers,
- Save non-secret settings (`PLEX_TAILSCALE_HOST`, `PLEX_OWNER_EMAIL`) to `~/.config/plex/tailscale.env`,
- Start all 5 hardened containers (`plex-tailscale`, `plex-caddy`, `plex-app`, `plex-broker`, `plex-egress-proxy`),
- Wait for the Let's Encrypt HTTPS certificate to finish provisioning,
- Run [`scripts/verify_phase2_tailscale.sh`](../scripts/verify_phase2_tailscale.sh) to verify all 16 Phase 2 security gates.

### Step 5 — Open on iPhone / Mac (Optional PWA Home Screen Icon)
1. Install the official **Tailscale** app on your iPhone (and/or Mac), sign into the same account, and toggle Tailscale **ON**.
2. Open Safari and go to:
   `https://plex-ingress.<your-tailnet>.ts.net`
   *(Tailscale authenticates you automatically—no login token prompt needed.)*
3. On iPhone Safari, tap **Share → Add to Home Screen** for a native full-screen Plex icon.

---

## Optional: Local Google OIDC (`oauth2-proxy`, Phase 1)

If you prefer "Sign in with Google" on `http://127.0.0.1:8443` instead of the local bearer token:

1. In Google Cloud Console → **APIs & Services → Credentials**, create an **OAuth client ID** of type **Web application** (separate from the Desktop client used by `plex --authenticate`).
2. Add authorized redirect URI: `http://127.0.0.1:8443/oauth2/callback`.
3. Run:
   ```bash
   ./scripts/setup_self_hosted.sh --oauth
   ```

---

## Day-2 Operations

### Restarting After Reboot
- **Phase 2 (Tailscale Serve):**
  ```bash
  docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.tailscale.yml up -d
  ```
- **Phase 1 (Local loopback):**
  ```bash
  docker compose up -d
  ```

### Emergency Kill Switch (`S18`)
Immediately freezes **both** `plex-app` and `plex-broker` (`503`) while keeping the separate Admin Audit endpoint (`:8444`) readable:

```bash
touch ~/.config/plex/control/KILL_SWITCH   # Freeze immediately
rm ~/.config/plex/control/KILL_SWITCH      # Resume (~1s VirtioFS cache)
```

### Reading the Tamper-Isolated Broker Audit Log (`S10`)
- **Phase 2 (from any Tailscale-connected device):**
  ```bash
  curl -H "Authorization: Bearer $(cat ~/.config/plex/server-secrets/admin_token)" \
    "https://plex-ingress.<your-tailnet>.ts.net:8444/admin/v1/audit?limit=30"
  ```
- **Phase 1 (local loopback):**
  ```bash
  curl -H "Authorization: Bearer $(cat ~/.config/plex/server-secrets/admin_token)" \
    "http://127.0.0.1:8444/admin/v1/audit?limit=30"
  ```

### Rotating Server Secrets (`S06`)
```bash
python3 scripts/init_server_secrets.py --force
docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.tailscale.yml restart plex-app plex-broker
```

### Re-Running Security Gate Audits (`S23`)
```bash
pytest -q
./scripts/verify_phase1_containers.sh        # When Phase 1 is running
source ~/.config/plex/tailscale.env && ./scripts/verify_phase2_tailscale.sh   # When Phase 2 is running
```

---

## Troubleshooting

- **iPhone cannot connect to `https://plex-ingress.<your-tailnet>.ts.net`:**
  1. Confirm Tailscale is toggled **ON** on your iPhone and signed into the exact same account.
  2. Confirm your MacBook is awake and Docker Desktop is running (`docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.tailscale.yml ps`).
  3. Check certificate status: `docker compose --env-file ~/.config/plex/tailscale.env -f docker-compose.tailscale.yml exec -T plex-tailscale tailscale status`.
- **`401 Unauthorized` on the UI in Phase 2:**
  - Confirm your Tailscale login email matches BOTH `PLEX_OWNER_EMAIL` in `~/.config/plex/tailscale.env` AND `~/.config/plex/server-secrets/oidc_allowed_emails`.
  - Note: Tagged devices do not send `Tailscale-User-Login` and are intentionally denied (`S15`). Access Plex from a personal user-owned device (iPhone/Mac).
- **Google Calendar or Tasks returns `502`:**
  - Check OAuth token health via Admin Origin (`/admin/v1/oauth/status`). If a refresh token was revoked, run `plex --authenticate` on the MacBook host and restart `plex-broker`.
  - Inspect Squid logs (`docker compose -f docker-compose.tailscale.yml logs --tail=30 plex-egress-proxy`) to confirm no required Google API hostname was denied.
