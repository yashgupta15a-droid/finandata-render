# Finandata Mobile V1 architecture

## Deployment topology

```text
Android / iOS (Expo React Native)
  | HTTPS + short-lived Bearer session
  v
Existing Finandata FastAPI service on Render
  |-- Existing market-data service / Upstox transport
  |-- Existing positions, Greeks, payoff and Strategy Lab routes
  |-- Existing broker-health and copy-reconciliation routes
  |-- Existing risk engine and emergency-stop route
  |-- Existing orders, margins and news routes
  v
Existing SQLite persistent disk + existing copy-trading background engine
  |-- Upstox master: Rakesh
  |-- Upstox follower 1: Yash
  |-- Upstox follower 2: Garima
  |-- Zerodha follower 3: Manisha
```

## Authentication boundary

The app posts the existing web-terminal username/password to `POST /api/mobile/session`. The backend validates them, creates a cryptographically random 48-byte URL-safe bearer token, stores only its SHA-256 digest in SQLite, and returns a 12-hour expiry. The mobile client stores the token using Expo SecureStore. Every existing protected API route accepts either the browser's existing HTTP Basic credentials or a valid bearer session. A logout revokes the token server-side. Failed sign-in attempts are throttled per remote address.

## Execution boundary

The phone never receives Upstox/Zerodha access tokens, API secrets, SSH keys or Telegram secrets. Broker requests continue to originate from the existing server. Copy trading remains the existing background engine. The mobile UI can inspect status and call the existing reconciliation endpoint, which only checks known follower order IDs. It does not resubmit unknown/failed orders. Manual order preview and confirmation use existing guarded routes and remain subject to all server-side live gates, risk locks and broker checks.

## Mobile screens

- Home: NIFTY, BANK NIFTY, GIFT NIFTY, MCX crude, account configuration and latest news.
- Positions: account-level open positions, quantity/lots, position Greeks, native one-lot Greeks and expiry payoff/breakeven series.
- Strategy Lab: NIFTY/BANKNIFTY expiry selection, delta band, Iron Condor/short strangle/single PE/single CE, account selection and time-to-expiry payoff scenarios.
- Copy: four account connectivity checks, order-book health, mapping summaries and safe manual reconciliation.
- Risk: broker risk snapshot, account breakdown, capital baseline configuration, risk evaluation and emergency stop.
- More: manual order preview/confirmation, order books, margin balances, latest-first news, push-token registration and sign-out.

## Known first-release limitations

- Expo push token registration is implemented; dispatch of copy-engine and risk events to Expo's push gateway is not yet connected.
- Broker OAuth renewal remains the existing server-side process. The mobile client does not perform broker OAuth or store broker credentials.
- The app source is included, but no Android APK/AAB or iOS IPA is generated in this build environment. App signing, EAS project setup, bundle/package IDs, icons and store metadata are required before distribution.
- A device-level build/install and live API acceptance test must be completed against the user's Render service before enabling operational use.
