# Cloudflare Worker — Relais Directus FFBB (`ffbb-directus-proxy`)

Relais HTTP lecture seule (`GET`/`HEAD`) permettant à `ffbb-data-client` d'interroger l'API Directus officielle (`https://api.ffbb.com`) sans subir le blocage BunnyCDN sur les IP résidentielles.

## Sécurité
- Authentification obligatoire par secret partagé dans l'en-tête `X-FFBB-Proxy-Secret` (comparaison en temps constant).
- Liste blanche stricte des préfixes relayés : `/items/`, `/assets/`, `/json/`, `/server/` (plus `/health`).
- Aucun secret n'est stocké dans ce dépôt : le secret est injecté côté Cloudflare via `PROXY_SECRET`.
- Sur refus BunnyCDN WAF (`403 text/html`), le relais retourne immédiatement la réponse sans basculer sur une autre origine et applique un cache négatif court (60 s) pour ne pas amplifier les blocages.

## Déploiement avec Wrangler
```bash
cd workers/ffbb-directus-proxy
npx wrangler secret put PROXY_SECRET
npx wrangler deploy
```

## Configuration côté `ffbb-data-client`
```bash
export FFBB_ENABLE_DIRECTUS=1
export API_FFBB_BASE_URL="https://ffbb-directus-proxy.<account>.workers.dev/"
export FFBB_DIRECTUS_PROXY_SECRET="<votre-secret>"
```
