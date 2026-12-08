# Finandata Mobile (Android + iOS)

React Native + Expo client for the existing Finandata FastAPI/Render service.

## Local setup

```bash
cp .env.example .env
# Edit .env and set EXPO_PUBLIC_API_BASE_URL to your existing public HTTPS Render URL
npm install
npx expo start
```

Use a physical iPhone or Android device to test broker dashboards and notification registration. A local simulator can be used for the UI, but the Render API and its broker credentials must be reachable.

## Release builds

```bash
npx eas-cli@latest login
npx eas-cli@latest build:configure
npx eas-cli@latest build --platform android --profile production
npx eas-cli@latest build --platform ios --profile production
```

Set the final iOS bundle identifier / Android package, app icon, splash artwork, Apple signing and Play signing before store submission. Add the EAS project ID during `eas build:configure` to enable Expo push-token provisioning.

## Security

The app uses the existing Finandata web-terminal username/password once at sign-in. The backend exchanges these for a revocable 12-hour bearer session; the app stores that token in SecureStore (Keychain / Keystore). Never put broker access tokens, API keys, SSH private keys or Telegram secrets in this app.
