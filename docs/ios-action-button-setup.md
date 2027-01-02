# 📱 iOS Action Button Setup Guide

> Launch your AI Companion in voice-ready mode with a single press of the Action Button on your iPhone 15 Pro / Pro Max (or newer).

---

## Prerequisites

| Requirement | Details |
|---|---|
| **Device** | iPhone 15 Pro / Pro Max or newer with Action Button |
| **iOS Version** | iOS 17.0 or later |
| **AI Companion** | Running behind HTTPS (e.g., `docker-compose.production.yml` + Caddy with your domain) |
| **Signed-in Tab / PWA** | Authenticated session in the installed PWA (sessions are stored per tab/PWA context in `sessionStorage`) |

> [!IMPORTANT]
> iOS Safari requires **HTTPS** (or `localhost`) for Service Workers and microphone access (`getUserMedia`). Use Caddy (`Caddyfile` + `docker-compose.production.yml`) or a trusted HTTPS reverse proxy/tunnel with your domain rather than plain HTTP over a LAN IP.

---

## Step 1 — Install the PWA

1. Open **Safari** on your iPhone.
2. Navigate to your HTTPS AI Companion URL:
   ```
   https://<your-domain>
   ```
3. Sign in to your account inside Safari or after installing.
4. Tap the **Share** button (square with an upward arrow), then tap **Add to Home Screen**.
5. Name it **AI Companion** and tap **Add**.

> [!TIP]
> You must use **Safari** to install a Home Screen PWA on iOS. Note that auth tokens live in `sessionStorage`, so signing out or closing the OS-killed PWA process may require signing in again depending on iOS lifecycle state.

---

## Step 2 — Create an Apple Shortcut

The PWA manifest and `App.jsx` support the `/?mode=voice` launch shortcut, which opens the app and moves focus directly to the microphone button (recording starts only after you activate the button, preventing unintended background capture).

1. Open the **Shortcuts** app on your iPhone.
2. Tap **+** to create a new shortcut.
3. Add the **Open URLs** action.
4. Enter:
   ```
   https://<your-domain>/?mode=voice
   ```
   *(You can also create a second shortcut for `https://<your-domain>/?tab=characters` to jump straight to the character/avatar drawer.)*
5. Rename the shortcut to **AI Companion — Voice** and tap **Done**.

---

## Step 3 — Assign to the Action Button

1. Open **Settings** -> **Action Button**.
2. Swipe to **Shortcut**, tap **Choose a Shortcut**, and select **AI Companion — Voice**.

---

## Step 4 — Test It

1. Press and hold the Action Button.
2. The AI Companion PWA opens (prompting for sign-in if the tab session has expired or was cleared) and focuses the microphone button.
3. Tap the microphone button to unmute and begin hands-free Voice Activity Detection (VAD).

---

## Troubleshooting

### Microphone permission fails or is unavailable
- **HTTPS required**: Confirm the URL uses `https://` with a valid certificate (e.g., Caddy Let's Encrypt TLS). Plain `http://` LAN IPs are blocked by iOS for microphone access.
- **Safari permissions**: Check **Settings -> Safari -> Microphone** and confirm access is allowed for your domain.

### Shortcut opens Safari instead of focusing voice cleanly
- Ensure the installed PWA is on your Home Screen and the URL matches the exact `https://<your-domain>/?mode=voice` origin.

### Recording works but transcription fails
- Check backend logs (`docker compose -f docker-compose.production.yml logs backend`, or `docker compose logs backend` in development) and confirm you have credits remaining (`0` starting balance on newly registered accounts; see [README.md](../README.md)) and that your configured `STT_MODE` (`local` GPU Whisper or `cloud` with `STT_API_KEY`) is healthy via `/api/health`.
