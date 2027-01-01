# Plex Universal Frontend (React Native + Expo)

Runs on **iPhone (Expo Go / iOS Dev Build)**, **Android**, and **Desktop / Web** from one TypeScript codebase, connecting privately through your standalone Tailscale Gateway (`gateway_stack/`).

## Quick Start (Expo Go & Web/Desktop)

> On macOS with Homebrew Node, put `/opt/homebrew/bin` first on `PATH` (Node 24).

```bash
cd frontend
PATH="/opt/homebrew/bin:$PATH" npx expo start
```

- **iPhone (Expo Go)**: Turn on the Tailscale app on your iPhone, scan the Expo QR code, then tap **Gateway** in the app and enter `https://plex-ingress.<your-tailnet>.ts.net` (or set `EXPO_PUBLIC_PLEX_URL` in `frontend/.env.local`, which is gitignored).
- **Web / Desktop**: Press `w` in the Expo terminal, or export a static bundle (`npx expo export --platform web`) to serve directly from the Tailscale origin.

## iOS Live Activities (Lock Screen & Dynamic Island)

- **Expo Go / Web**: Renders the live 1-second ticking **Live Activity Banner** (`src/components/LiveActivityBanner.tsx`) showing Previous · Current (remaining countdown, progress bar, `-5m/+5m/+15m`) · Up Next.
- **Native iOS Lock Screen / Dynamic Island (`ActivityKit`)**: `NSSupportsLiveActivities: true` is already configured in `app.json`, and `src/native/liveActivity.ts` forwards live state updates to `NativeModules.PlexLiveActivity`. Because Apple requires a signed WidgetKit extension for Lock Screen Live Activities, generate a native iOS dev build when ready:
  ```bash
  PATH="/opt/homebrew/bin:$PATH" npx expo prebuild --platform ios
  ```
