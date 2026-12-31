# Release Notes - FFBB Data Client

## Version 2.8.0 (Latest Release)

### Nouveautés
- **Endpoint logo de club O(1)** : ajout de `GET/HEAD /api/v1/club/{club_ref}/logo` (ID organisme, code club FFBB ou UUID) via l'index national `index.json` (`by_org_id` / `by_code`) embarqué dans `logos-national.tar.gz`, avec replis locaux, fallback Meilisearch *singleflight* et cache borné hit/miss.
- **Identifiant organisme adverse sur les matchs de club** : `GET /api/v1/club/{organisme_id}/matches` expose désormais `opponentOrganismeId` (additif, zéro appel API supplémentaire) sur les chemins Directus, Meilisearch et archive officielle. Les consommateurs peuvent rapprocher matchs et classements en ID-First, y compris pour les ententes `IE - CTC` sans logo.
- **Validation des images & exemption auth** : validation Pillow avant écriture dans le pack national et alignement de `FFBB_API_KEY_ALLOW_ASSETS` sur `/api/v1/club/{club_ref}/logo`.

### Correctifs
- Journalisation des erreurs de repli dans `sync_logos.py`.
- Récupération des tags Git pendant le build Docker et redéploiement automatique de GitHub Pages après publication PyPI.
- Isolation du test PIL dans `test_sync_logos.py` via `importorskip`.

### Documentation
- Documentation de `GET /api/v1/club/{id_or_code}/logo` dans le `README.md` et sur la landing page.

---

## Version 2.7.0

### Nouveauté
- **Identifiants d'équipe** ([#87](https://github.com/nickdesi/ffbb-data-client/pull/87)) : les rencontres de poule et de club exposent les identifiants d'engagement FFBB et d'équipe Score'n'co lorsqu'ils sont disponibles.

### Correctifs
- **Engagements de poule** ([#86](https://github.com/nickdesi/ffbb-data-client/pull/86)) : le repli recherche les engagements officiels des poules absentes de l'index des compétitions.
- **Panne Score'n'co** ([#88](https://github.com/nickdesi/ffbb-data-client/pull/88)) : les réponses concernées signalent une dégradation et évitent de mettre en cache une réponse partielle comme complète.
- **Classements et cache** ([#89](https://github.com/nickdesi/ffbb-data-client/pull/89)) : une équipe n'alimente plus plusieurs lignes du classement calculé et les rencontres en cache sont protégées des modifications des appelants.

---

## Version 2.6.1

### Correctifs
- **Repli Directus** : après un refus BunnyCDN, le SDK et le relais n'essaient plus d'autres en-têtes ou origines. Le disjoncteur bloque aussi les requêtes encore en attente, laissant les sources de repli prendre le relais.
- **Logos nationaux** : la synchronisation limite la cadence des téléchargements et respecte `Retry-After`. Si le refus persiste ou que l'attente dépasse le budget du lot, le dernier pack publié est conservé.
- **Docker** : `/health` vérifie le conteneur sans appeler les services amont. `/health/ready` reste disponible pour surveiller les dépendances. Les deux workers par défaut se partagent le budget Directus.

---

## Version 2.6.0

### Nouveauté
- **Identifiants d'équipe Score'n'co ([#84](https://github.com/nickdesi/ffbb-data-client/pull/84))** : `GET /api/v1/poule/{poule_id}` peut désormais renvoyer `idScorencoEquipe1` et `idScorencoEquipe2` sur les rencontres enrichies par Score'n'co. Ces champs permettent de suivre les équipes d'une phase à l'autre ; les identifiants officiels ne changent pas.

### Correctifs
- `/openapi.json` utilise la version du paquet installé. Les builds Docker ne reprennent plus automatiquement le dernier tag distant.
- La synchronisation des logos respecte l'origine configurée et le menu du site s'adapte aux petits écrans.

---

## Version 2.5.8

### 🔓 Résolution du `403` BunnyCDN WAF sur le Cloudflare Worker (`#83`)
- **Suppression de `Referer`/`Origin` navigateur (`workers/ffbb-directus-proxy/worker.js`, `config.py`)** : BunnyCDN renvoie désormais un `403` HTML sur `api.ffbb.com` lorsque `Referer`/`Origin` (`https://competitions.ffbb.com`) sont envoyés avec le User-Agent mobile Android FFBB. Leur retrait rétablit instantanément les réponses `200 OK` JSON.
- **Repli multi-origine dans le Worker (`worker.js`)** : basculement automatique vers `https://api.ffbb.app` si `https://api.ffbb.com` renvoie un `403` HTML.

---

## Version 2.5.7

### 🛡️ Repli complet du calendrier club en cas de blocage WAF Directus (#83) & Image Docker GHCR (#82)
- **Fallback complet sur `/api/v1/club/{organisme_id}/matches` (`clubs.py`, `#83`)** : lorsque `FFBB_ENABLE_DIRECTUS=1` et que Directus est bloqué par le WAF BunnyCDN (`waf_blocked`) ou ne renvoie aucune rencontre, le endpoint délègue désormais immédiatement au pipeline complet **Meilisearch + Score'n'co + SportsRegions + Archive SQLite** au lieu de la seule fenêtre glissante Meilisearch, évitant un retour à 0 rencontre pendant les trêves.
- **Image Docker multi-arch GHCR (`#82`)** : publication automatisée sur `ghcr.io/nickdesi/ffbb-data-client` pour `linux/amd64` et `linux/arm64`, avec `FFBB_ENABLE_DIRECTUS=1` par défaut.
- **OpenAPI, site & tests** : déclaration des `securitySchemes` (`X-API-Key` / `Bearer`) dans `/docs`, mise à jour de la documentation d'auto-hébergement et nouveaux tests unitaires serveur.

---

## Version 2.5.6

### 🔒 Authentification optionnelle `FFBB_API_KEY` & Auto-hébergement autonome
- **Garde optionnelle `FFBB_API_KEY` sur le serveur FastAPI (`middleware.py`)** : désactivée par défaut pour que tout auto-hébergement local fonctionne sans configuration. Dès que `FFBB_API_KEY` est définie (une ou plusieurs clés séparées par des virgules), `/api/*` exige `X-API-Key` ou `Authorization: Bearer <clé>` (comparaison en temps constant), avec support de `FFBB_API_KEY_TRUSTED_ORIGINS` et `FFBB_API_KEY_ALLOW_ASSETS=1`.
- **Clarté sur l'auto-hébergement (`README.md`, `website/index.html`)** : bandeau `[!IMPORTANT]` en haut du `README.md` précisant qu'il n'y a plus d'instance publique ouverte et guidant chaque utilisateur vers son propre déploiement autonome (SDK Python, serveur FastAPI et passerelle Edge optionnelle).
- **Worker (`wrangler.toml`)** : désactivation de `workers.dev` (`workers_dev = false`) pour limiter l'exposition au seul domaine personnalisé.

---

## Version 2.5.5

### ⚡ Directus-First par défaut (#80), Zéro Alerte CodeQL & Worker Cache Optimisé
- **Scores & engagements temps réel par défaut (`FFBB_ENABLE_DIRECTUS=1`, `#80`)** : le SDK et le serveur FastAPI activent désormais Directus en priorité par défaut (centralisé dans `is_directus_enabled()`), garantissant la fraîcheur des scores du week-end dès leur publication sur `competitions.ffbb.com` sans attendre la réindexation Meilisearch. Le repli automatique Meilisearch reste actif et `FFBB_ENABLE_DIRECTUS=0` permet toujours de forcer le mode Meilisearch seul.
- **Zéro alerte CodeQL (0/0)** : suppression définitive des cycles d'imports serveur (`compat.py`, `trim_asset_cache` dans `routers/assets.py`), déclaration `__all__` dans `server/app.py` et résolution des `except` vides.
- **Optimisation cache Edge (`worker.js`)** : normalisation des query params triés, TTL `60 s` sur `/items/configuration` et `180 s` sur `/items/`, sans double couche redondante.
- **Documentation & site** : ajout d'un schéma architectural Mermaid complet dans `README.md` et alignement `Directus-First` sur `README.md`, `website/index.html` et `website/llms-full.txt`.

---

## Version 2.5.4

### 🚀 Zéro 500 sur archives Directus, Edge Cache Worker (`caches.default`), `stale-if-error` & Purge RAM
- **Élimination des `500` sur `403` Directus & BunnyCDN WAF** : `DataSourcePipeline.resolve` tente le fallback Meilisearch puis convertit les `403` Directus (archives / champs restreints sur `rencontre`, `salle`, etc.) en `404` cachable (`s-maxage=3600`) et les blocages BunnyCDN WAF en `503` (`Retry-After: 30`, `no-store`).
- **Disjoncteur WAF durci** : plus de rafale de 4 retries UA en mode proxy Worker (`X-FFBB-Proxy-Secret`), circuit maintenu fermé pendant les sondes directes et log d'avertissement dédupliqué.
- **Support `HEAD /api/v1/assets/{asset_id}`** : suppression des `405` avec en-têtes complets (`Content-Length`, `ETag`, `304`) et invalidation automatique lors d'une mise à jour locale.
- **Cloudflare Worker `ffbb-directus-proxy` (`ffbb-proxy.desimone.fr`)** : activation du cache Edge `caches.default` (clé normalisée sans `Authorization`, `/items/configuration` exclu) et exposition de `x-worker-cache-status` (`MISS` → `HIT`).
- **`stale-if-error` & maîtrise RAM** : ajout de `stale-if-error=86400` sur les `Cache-Control` publics, purge proactive des caches LRU expirés (`trim_runtime_caches`), bornage SQLite (`PRAGMA cache_size=-4000`, `shrink_memory`) et `malloc_trim(0)` glibc dans le watchdog mémoire.

---

## Version 2.5.3

### 🛡️ Fraîcheur Directus, Intégrité des Caches & Refactorisation `get_club_matches`
- **Fraîcheur des engagements `/api/v1/club/{id}/teams` (`#79`)** : lorsque Directus est activé (`FFBB_ENABLE_DIRECTUS=1`), l'endpoint interroge désormais Directus en priorité (cache singleflight 10 min `_club_teams_cache`) avec repli automatique Meilisearch (`DEGRADED_CACHE_CONTROL`) uniquement en cas d'indisponibilité ou de cooldown `429`. Les nouvelles phases (ex. Phase 3) apparaissent immédiatement sans attendre la réindexation Meilisearch.
- **Zéro cache-poisoning sur les replis dégradés** : `/api/v1/poule/{id}` et `/api/v1/poule/{id}/classement` ne mettent plus en cache les réponses Meilisearch servies en repli lorsque Directus est activé, et les clés de cache de `/api/v1/rencontre/{id}`, `/api/v1/salle/{id}` et `/api/v1/competition/{id}` isolent désormais le mode Directus.
- **Robustesse `pipeline.py`, `assets.py` & `token_manager.py`** : protection des doubles pannes Directus + Meilisearch dans `DataSourcePipeline.resolve`, ETag basé sur le hash SHA-256 du contenu et vrais codes HTTP `503`/`429` (`Cache-Control: no-store`, `Retry-After`) sur `/api/v1/assets/{asset_id}`, et suppression de la boucle multi-User-Agent inutile en mode proxy Worker dans `TokenManager`.
- **Maintenabilité serveur (`clubs.py`)** : découpage de `get_club_matches` (852 → 138 lignes) en helpers purs typés et pipelines séparés (Meilisearch, Directus fast-path 1-requête, Directus N+1), sans changement de contrat HTTP.

---

## Version 2.5.2

### ⚡ Performance, Singleflight & Robustesse Directus / Worker Edge Cache
- **Caches singleflight mutualisés (`AsyncSingleflightCache`)** : ajout d'un cache LRU borné avec dédoublonnage concurrent isolé par `asyncio.shield` sur `/api/v1/salle/{id}`, `/api/v1/rencontre/{id}`, `/api/v1/poule/{id}`, `/api/v1/poule/{id}/classement`, `/api/v1/competition/{id}`, `/api/v1/saisons` et `/api/v1/lives` (sans jamais cacher les réponses dégradées).
- **Salles & Logos optimisés** : anti-stampede singleflight sur `resolve_exact_salle_address_async`, résolution parallèle salle + logo adversaire dans `get_club_matches`, et support `ETag` / `304 Not Modified` + singleflight + cache 512 logos sur `/api/v1/assets/{asset_id}`.
- **Relais Cloudflare Worker (`ffbb-directus-proxy`)** : timeout amont `12s` (`504`/`502` JSON propre) et cache Edge Cloudflare différencié par route (`/assets/` 24h, salles/saisons/compétitions 10 min, `/items/` 60s, `/json/lives*` 15s, jamais sur `403`/`429`/`5xx`).
- **Durcissement transport SDK** : correction du contournement du disjoncteur WAF, correction de la fuite de sémaphore dans `DirectusRateLimiter` sur annulation, verrouillage strict de `TokenManager` en mode proxy Worker, refresh de token async non-bloquant, compression `GZipMiddleware` et sondes `/health/ready` en parallèle.

---

## Version 2.5.1

### 🛡️ Résilience HTTP 429 adaptative (AIMD & Fast-Fail) et correctifs logos locaux
- **Régulation adaptative HTTP `429`** : `DirectusRateLimiter` applique désormais un cooldown exponentiel avec jitter (`3,5 s → 60 s`) et une réduction/remontée progressive du débit effectif (AIMD), en respectant l'en-tête `Retry-After` (numérique ou HTTP-date RFC 9110, plafonné à `120 s`).
- **Fin des faux HTTP `500` en cas de rate-limit amont** : pendant un cooldown actif, `DataSourcePipeline.resolve()` (et les appels Directus directs dans `clubs.py`) basculent immédiatement sur Meilisearch (`DEGRADED_CACHE_CONTROL`, `s-maxage=300`) ou renvoient un **HTTP `429`** propre avec `Retry-After` et `Cache-Control: no-store`.
- **Propagation SDK** : `FFBBRateLimitError` expose désormais l'attribut optionnel `retry_after: float | None`.
- **Logos locaux** : application du fallback local sur les dataclasses `organisme` Directus, ajout des badges ORB / Villemontais 1969 et SJBAGB.
- **Maintenance CI** : retrait des workflows de discovery obsolètes (`#78`) et formatage de `test_319_local_logo_fallback.py`.

---

## Version 2.5.0

### 🚀 Relais Directus via Cloudflare Worker (Fin du blocage BunnyCDN 403) & Pack Logos National
- **Cloudflare Worker Directus Proxy (`workers/ffbb-directus-proxy/`)** : déploiement d'un relais HTTP lecture seule (`GET`/`HEAD`) protégé par secret partagé (`X-FFBB-Proxy-Secret` vérifié en temps constant) et liste blanche stricte (`/items/`, `/assets/`, `/json/`, `/server/`, `/health`), permettant à `ffbb-api` et au SDK Python d'interroger `api.ffbb.com` sans blocage BunnyCDN 403.
- **Intégration native dans le SDK** : nouvelle variable `FFBB_DIRECTUS_PROXY_SECRET` injectée uniquement vers `API_FFBB_BASE_URL` (`ApiFFBBAppClient` et `TokenManager`) et automatiquement masquée dans `SecureLogger`.
- **Routes `/api/v1/poule/{id}` et `/classement` Directus-first (`FFBB_ENABLE_DIRECTUS=1`)** : retour aux données fédérales Directus natives (calendriers nationaux complets, toutes phases, classements officiels avec forfaits/pénalités), tout en conservant Meilisearch + Archive SQLite + SportsRegions/Score'n'co en filet de repli automatique (et en mode par défaut `FFBB_ENABLE_DIRECTUS=0` sans Worker).
- **Zéro dépendance tierce non officielle** : suppression complète du fallback expérimental SundayHeroes.
- **Pack national de logos (2 754+ logos WebP 256×256)** : synchronisation hors Git via GitHub Release `logos-national` et chargement runtime par `ETag`.

---

## Version 2.4.42

### 🎯 Official Mobile Base URL Switch (`api.ffbb.com`) & Live Directus Recovery
- **Default Base URL Switch**: Switched `API_FFBB_BASE_URL` default from `https://bo.ffbb.com/` to `https://api.ffbb.com/`. Reverse engineering of the official FFBB React Native Hermes app bundle (`com.ffbb.ffbb` v2.4.1) proved that the official mobile app targets `https://api.ffbb.com` (Pullzone `5204911`), whereas `bo.ffbb.com` (Pullzone `6828445`) is the locked-down administrative back-office.
- **Dynamic Configuration & Token Resolution**: Dynamic bootstrapping on `GET /items/configuration` now succeeds in real-time, yielding valid `key_dh` and `key_ms` tokens.
- **Multi-Host Fallback Hierarchy**: `TokenManager` now evaluates candidate hosts in order: `[API_FFBB_BASE_URL, https://api.ffbb.com/, https://api.ffbb.app/, https://bo.ffbb.com/, https://bo.ffbb.app/]`.

---

## Version 2.4.41

### 📱 Official FFBB Mobile App User-Agents & Targeted WAF Fallback
- **Official Mobile User-Agents**: Added authentic User-Agents extracted from the official FFBB React Native mobile application (Hermes bytecode):
  - Android: `FFBB/1.6.7.42 Dalvik/2.1.0 (Linux; U; Android 5.1.1; Android SDK built for x86 Build/LMY48X)` (now default)
  - iOS: `FFBB/1.6.4.176 CFNetwork/897.15 Darwin/17.5.0 (iPhone/6s iOS/11.3)`
  - Safari iOS: `Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15`
- **Targeted Fallback Rotation & Circuit Unlocking**:
  - Re-introduced resilient `FALLBACK_USER_AGENTS` rotation in `http_get`, `http_post`, `http_get_async`, and `http_post_async` upon receiving BunnyCDN 403 HTML.
  - Added `reset_host_waf_block()` to ensure each candidate User-Agent gets executed without premature tripping of the 600s circuit breaker.
  - Full support in `TokenManager._fetch_configuration` across Directus origins.

---

## Version 2.4.40

### 🛡️ BunnyCDN WAF: circuit breaker instead of evasion
- **Per-host WAF circuit breaker**: a BunnyCDN 403 opens the circuit for `FFBB_WAF_COOLDOWN_SECONDS` (default 600 s). Subsequent calls fail instantly with no network traffic, then the host is probed again.
- **User-Agent rotation and 403 retries removed**: measured ineffective (all User-Agents blocked, even with a valid bearer); they only multiplied outbound requests.
- **Exact Meilisearch fallback**: organisme by `id`, engagements by `codeClub`, club matches filtered by club code. Fixes the previous fuzzy fallback that returned other clubs' matches.
- **Honest degraded mode**: `degraded: true` + `Cache-Control: no-store` on poule endpoints, `X-FFBB-Data-Source: meilisearch-window` on club matches, `directus: waf_blocked` readiness and `ffbb_upstream_waf_blocked_seconds` metric.
- **Club matches date filter**: `date_from` / `date_to` on `GET /api/v1/club/{id}/matches`.

---

## Version 2.4.39

### 🚀 Live Next.js Bundle Probing & Automatic Origin Discovery
- **Autonomous Origin Extraction**: Introduced `probe_ffbb_web_origins` in `ffbb_data_client.utils.web_probe` to dynamically parse Next.js chunks from `www.ffbb.com` and identify operational Directus (`bo.ffbb.com`, `bo.ffbb.app`) and Meilisearch endpoints.
- **Discovery Refresh**: Synchronized live API endpoint specifications and models with Directus production back-office.

### 🔒 CodeQL Security & Zero-Cycle Architecture
- **Cyclic Import Elimination (CodeQL #19)**: Decoupled `TokenManager` from `http_requests_utils`, ensuring a strictly hierarchical utility architecture.
- **Empty-Except Documentation (CodeQL #66 & #67)**: Clarified defensive boundary inspection in WAF detection logic.
- **Zero BunnyCDN Fallback**: Completely expunged deprecated `api.ffbb.app` host references from configuration resolution.

### 🌐 Official Website & Metadata Sync
- Synced `softwareVersion` and documentation links to v2.4.39.

---

## Version 2.4.37

### 🚀 Directus Production Origin (`bo.ffbb.com`) & Multi-Mirror Failover
- **Definitive 403 Elimination**: Switched Directus base origin from deprecated `https://api.ffbb.app/` to `https://bo.ffbb.com/` (with automatic failover to `https://bo.ffbb.app/`), bypassing all BunnyCDN WAF 403 Forbidden lockouts.
- **Dynamic Mirror Resolution**: Transparent fallback mechanism across official backend mirrors on transient failures.
- **Environment Configuration**: Added first-class support for `API_FFBB_BASE_URL`, `FFBB_USER_AGENT`, `HTTP_PROXY`, and `HTTPS_PROXY`.
- **Egress & Proxy Alignment**: Synchronized environment proxy detection between sync (`hishel`) and async transports.

---

## Version 2.4.6 (Latest Release)

### 🚀 FastAPI Lifespan & Connection Cleanup
- Implemented modern `@asynccontextmanager` lifespan on FastAPI app to guarantee non-leaking HTTP connection pools on server shutdown.

---

## Version 2.4.5

### 🔒 Complete CodeQL Pipeline Unification
- **Zero Raw Sinks**: All sync and async requests now route through sanitized retry wrappers.

---

## Version 2.4.4

### 🔒 Complete CodeQL SSRF Mitigation (CWE-918)
- **SSRF Taint Graph Elimination**: Reconstructed HTTP request targets via parsed components in `http_requests_utils.py` and `retry_utils.py`.

---

## Version 2.4.3

### 🔒 Complete CodeQL Security Hardening (CWE-117 & CWE-918)
- **Log Injection Elimination**: Direct sanitization of all log messages and format arguments across `secure_logging.py`.
- **SSRF Elimination**: Explicit URL parsing, protocol whitelisting, and target sanitization across `http_requests_utils.py` and `retry_utils.py`.
- **FastAPI Path & Query Validation**: Strict range and pattern checks on all public API endpoints in `api.py`.
- **Documented Exception Fallbacks**: Clarified fallback logic in all empty `except` handlers.

---

## Version 2.4.2

### 🔒 Security Hardening (CodeQL / CWE-117 & CWE-918)
- **Log Injection Protection**: Sanitized CRLF sequences in log formatting within `secure_logging.py`.
- **SSRF Hardening**: Validated URL targets and protocols in `http_requests_utils.py`.
- **Explanatory Error Handling**: Documented all fallback exception blocks across `api.py` and `normalization.py`.

---

## Version 2.4.1

### 🐛 Bug Fixes & CI
- **Static Typing & Linter Compliance**: Resolved MyPy type narrowing issues in `api.py`, wrapped long regex patterns in `normalization.py`, and aligned Pyright configuration.

---

## Version 2.4.0

### 🚀 New Features & API
- **Embedded FastAPI Server**: Standalone or embeddable FastAPI application providing CORS-enabled REST endpoints for clubs, competitions, and match calendars with auto-generated Swagger UI.
- **Precise Venue Geocoding**: Enhanced gym & salle resolution delivering exact street addresses for both home and away matches.
- **Async Resource Cleanup**: Added explicit `aclose()` support across async clients with connection pool lifecycle management.

### 🐛 Bug Fixes & Refactoring
- **Model Import Paths**: Fixed direct module imports for `CategorieType` and `Niveau` to avoid deprecation warnings.
- **Repository Architecture Rules**: Documented PyPI release immutability and strict zero-guess versioning in `AGENTS.md`.

---

## Version 2.3.4

### 🔒 Security & Bug Fixes
- **Sensitive logging mitigation**: Masked authentication tokens in logging messages and format arguments (`CWE-532` / CodeQL compliance)
- **Directus compatibility**: Removed non-existent `nom` field from default `SaisonFields` to prevent Directus 403 errors

### 📱 Responsive Website & Documentation
- **Mobile optimization**: Full smartphone responsiveness on landing page (mobile hamburger drawer, fluid font scaling, CSS grid blowout prevention)
- **PyPI documentation**: Standardized README badges and absolute GitHub URLs for flawless rendering on PyPI

---

## Version 2.3.3

### 🚀 New Features
- **`search_many` / `search_many_async`**: run multiple independent Meilisearch searches concurrently (`asyncio.gather`) and return results in order — each `SearchSpec` is dispatched to the matching `search_multiple_<resource>_async` method
- **Keepalive workflow**: new `keep-ffbb-api-discovery-alive` workflow guarantees a daily FFBB API discovery run (auto-triggers when no run happened in the last 22 h)
- **Unit tests** for the FFBB API discovery script (`scripts/discover_endpoints.py`)

### ⚡ Performance
- **Concurrent Meilisearch pagination**: `recursive_smart_multi_search` / `recursive_smart_multi_search_async` now fetch pages in parallel (batches of 10, `asyncio.gather` async / `ThreadPoolExecutor` sync) instead of sequential round-trips — dividing pagination latency by the number of pages
- **Non-mutating queries**: pagination requests are now cloned (`dataclasses.replace`) instead of mutating the caller's `MultiSearchQuery` objects, removing cross-call state leaks
- **Slimmer wheel + HTTP connection reuse** + Meilisearch query deduplication

### 🏗 Refactor
- `api_ffbb_app_client.py` split into mixins (2408 → 113 lines)

### 🐛 Bug Fixes
- Codebase inconsistencies: `HitType` collision, deprecated `_models` imports replaced with direct submodules
- isort formatting in `niveau_models.py`
- CI: only run the matrix-matching tox env in the test job
- CodeQL alerts (imports) and isort ordering in `http_requests_utils`

### 📦 Misc
- Docs: improved README, rewrote SECURITY.md, added FUNDING.yml
- CI: AI PR reviewer migrated to `.cjs` (pagination + retry), simplified PR conflict resolution, refreshed FFBB API discovery artefacts (#57)
- Dependency bumps (checkout v7, CodeQL 4.37, setuptools ≥83, attest 4.1.1, cache v6, softprops/action-gh-release 3.0.1)

---

## Version 2.3.2

### 🐛 Bug Fixes
- Resolved token manager import cycle and synced tooling files
- CodeQL import and empty-except alerts
- Pre-commit fixes applied to pass CI

### 📦 Misc
- Updated PyPI README version block to 2.3.1
- Reverted invalid `workflows: write` permission on release-after-discovery-merge workflow

---

## Version 2.3.1

### ⚡ Performance
- Replaced Pydantic `TypeAdapter` with native parsers for faster deserialization
- Optimized HTTP connection reuse and parallel cache warming

### 🔒 Security & Quality
- Fixed code-scanning alerts (`md5` usage, unused global variables, Ruff S105 false positives)
- Resolved cyclic import between `token_manager` and `http_requests_utils`

### 🚀 CI/CD
- **AI Pull Request Reviewer** workflow added (static analysis, automatic comments, `bolt.md` conflict auto-resolver)
- Node.js 24 opt-in for all JavaScript actions
- GitHub Actions pipeline optimized with pip cache and tox
- Action upgrades: `actions/checkout` 4→6, `actions/setup-node` 4→6, `upload-artifact` v7 / `download-artifact` v8, `github/codeql-action` 4.35.5→4.36.x
- `hishel` dependency bumped to ≥1.3.0

---

## Version 2.2.0 (Previous Release)

### 🏗 Architecture Refactor

#### **Facade Pattern — FFBBDataClient Modularization**
- **REFACTOR**: `FFBBDataClient` split from a monolithic 2865-line file into three focused modules:
  - `ffbb_data_client.py` (272 lines) — thin public facade with factory and delegation
  - `_rest_facade.py` (1592 lines) — all REST API (Directus) methods
  - `_search_facade.py` (1020 lines) — all Meilisearch search methods
- **BACKWARD-COMPATIBLE**: All 167 public methods remain accessible directly on `FFBBDataClient` instances — zero breaking changes
- Methods delegated via `setattr` at construction time — no performance impact

#### **CI & Build Improvements**
- `pytest_asyncio_mode = "auto"` — prevents pytest-asyncio breaking changes across versions
- `isolated_build = True` in tox — proper PEP 517 builds with setuptools_scm
- `check_wrapper_parity.py` updated to scan facade files alongside the main client

### 🐛 Bug Fixes & Cleanup
- `CacheManager` docstring corrected — Redis backend documented as "planned"
- `readme_renderer[md]` moved to dev extras (was incorrectly in runtime dependencies)
- Orphaned `src/ffbb_api_client_v3/` directory removed
- `benchmark_search_organisme.py` moved to `scripts/`

---

## Version 2.1.0 (Previous Release)

### 🚀 Major Features & Improvements

#### **V2 Backport — New Meilisearch Indexes**
- **NEW**: `search_engagements()` and `search_formations()` methods (sync + async) search the `ffbbserver_engagements` and `ffbbserver_formations` Meilisearch indexes
- **NEW**: Full model coverage: `EngagementsHit`, `FormationsHit`, `FormationSession`, facet distributions, facet stats, query classes, and result types
- **NEW**: `filter`, `sort`, and `limit` parameters on **all** search methods — enables native Meilisearch filtering and sorting (e.g. `filter=['codePostal = "63000"']`, `sort=['libelle:asc']`)

#### **Architecture Improvements**
- **CHANGED**: `QueryFieldsManager` is now an ABC with abstract `get_fields()` — extensible for custom field strategies
- **SIMPLIFIED**: `FieldSet.BASIC` and `FieldSet.DETAILED` are now aliases for `FieldSet.DEFAULT` — single unified field set
- **EXTENDED**: `multi_search` now covers 9 indexes (added engagements + formations)

---

## Version 1.4.0

### 🚀 Major Features & Improvements

#### **Upstream Alignment (v1.4.0)**
- **NEW**: Cherry-picked model fixes and performance patches from upstream v1.4.0
- **IMPROVED**: `TeamRanking` and `OrganismeFields` models have been updated to reflect the latest state of the FFBB API schema

### ⚡ Performance Improvements

#### **HTTP & Session Management**
- **OPTIMIZED**: Drastically improved async session reuse in `_client.py` main client
- **ENHANCED**: Better connection pooling and HTTP robustness for high-throughput MCP usage
- **IMPROVED**: Utilities in `converter_utils.py` and `methods.py` optimized for faster parsing

### 🐛 Bug Fixes & Stability

- **FIXED**: Deserialization issues on missing or unexpected types across fields
- **FIXED**: Communes mapping and helper stability patches
- **HARDENED**: Better typing and safety when encountering undocumented JSON fields from the FFBB API

---

## Version 1.2.0 (Previous Release)

### 🚀 Major Features & Improvements

#### **Enhanced Token Management System**
- **NEW**: `TokenManager` class for automatic token resolution and centralized management
  - Fetches tokens from environment variables or FFBB API configuration endpoint
  - Uses HTTP-level caching via `CacheManager` for configuration requests
  - `FFBBTokens` dataclass for type-safe token handling
- **IMPROVED**: Simplified authentication workflow - no manual token management required
- **ADDED**: Automatic token validation and error handling

#### **Centralized Configuration Management**
- **NEW**: Centralized configuration module (`config.py`) with all API constants
  - `API_FFBB_BASE_URL`, `MEILISEARCH_BASE_URL` constants
  - `DEFAULT_USER_AGENT` for consistent API requests
  - Endpoint path constants (`ENDPOINT_CONFIGURATION`, `ENDPOINT_LIVES`, etc.)
  - Meilisearch endpoint path constants
- **IMPROVED**: Better maintainability with single source of truth for API URLs

#### **Enhanced Development Experience**
- **NEW**: Parallel test execution with pytest-xdist for faster CI/CD
- **IMPROVED**: Python 3.10 minimum requirement enabling modern language features
- **ADDED**: Comprehensive type annotations throughout the codebase
- **IMPROVED**: MyPy integration with strict type checking

#### **Code Quality & Performance**
- **IMPROVED**: Eliminated all MyPy errors and reduced Pylint warnings significantly
- **ADDED**: MyPy/Pyright configuration and type stubs
- **IMPROVED**: Code formatting and linting standards (Black, Ruff, Flake8)
- **OPTIMIZED**: Reduced test coverage gaps and improved test reliability

### 🔧 Technical Improvements

#### **API Client Architecture**
- **REFACTORED**: Clean separation between API clients and search clients
- **IMPROVED**: Better error handling and logging throughout the codebase
- **ADDED**: Secure logger usage in HTTP helpers (replacing print statements)
- **REFACTORED**: Singleton pattern for CacheManager to prevent multiple instances

#### **Testing Framework Enhancements**
- **BOOSTED**: Test coverage from 81% to 92% with 346 comprehensive tests
- **ADDED**: 51 missing coverage tests and removed 7 dead code functions
- **REFACTORED**: Hierarchical test directory structure for better organization
- **IMPROVED**: Dynamic competition IDs in tests to avoid 403 errors

#### **Model Architecture Refactoring**
- **REFACTORED**: Enforced 1 class = 1 file across all model modules
- **IMPROVED**: Consistent model field types aligned with actual API data
- **MIGRATED**: Models to use new converter_utils helpers (from_str, from_int, etc.)
- **ELIMINATED**: All from_none usage by typing 45 properties across 13 models

### 📚 Documentation & Examples

#### **Enhanced Examples**
- **NEW**: Advanced team ranking analysis example with real-world usage
- **IMPROVED**: Complete usage example with all major features demonstration
- **UPDATED**: Quick start example with modern TokenManager usage
- **ADDED**: Comprehensive example README with usage instructions

#### **Documentation Updates**
- **FIXED**: Critical bugs in README.rst (variable names, package structure)
- **UPDATED**: Migration guide for v1.1.0 and preparation for v1.2.0
- **IMPROVED**: Package structure documentation reflecting current architecture
- **STANDARDIZED**: TokenManager usage examples throughout documentation

### 🐛 Bug Fixes & Stability

- **FIXED**: Model field type mismatches with actual API responses
- **FIXED**: Parsing errors in search results (rencontres, organismes)
- **FIXED**: 403 errors from FFBB API by adding user-agent headers
- **FIXED**: Test flakiness with dynamic competition ID resolution
- **FIXED**: Niveau naming conflicts and dead code removal

### ⚡ Performance Improvements

- **OPTIMIZED**: Parallel test execution reducing CI/CD time
- **IMPROVED**: Efficient model conversion and data parsing
- **ENHANCED**: HTTP caching with CacheManager singleton
- **STREAMLINED**: Codebase with removed dead code and unused imports

### 🔄 Breaking Changes

- **BREAKING**: `TokenManager.get_tokens()` signature changed: `use_cache` parameter replaced by `cache_config`
- **BREAKING**: `TokenManager.clear_cache()` method removed - use `CacheManager().clear()` instead
- **BREAKING**: Python 3.9 support dropped - minimum version now 3.10

**Note**: These changes justify the minor version bump from v1.1.1 to v1.2.0

### 📦 Dependencies

- **UPDATED**: All tools to latest versions (pytest, black, ruff, mypy, etc.)
- **MAINTAINED**: Core dependencies remain compatible
- **IMPROVED**: Better Python 3.10+ compatibility and performance

### 🧪 Testing

- **ADDED**: 51 new test cases covering previously untested code
- **IMPROVED**: Test framework with parallel execution capabilities
- **ENHANCED**: Integration tests with real API validation
- **STABILIZED**: Test suite with dynamic IDs and reduced flakiness

---

## Migration Guide from v1.1.x to v1.2.0

### Token Management Updates
```python
# Before v1.2.0
tokens = TokenManager.get_tokens(use_cache=False)
TokenManager.clear_cache()

# After v1.2.0
tokens = TokenManager.get_tokens(use_cache=False)
from ffbb_data_client.utils.cache_manager import CacheManager
CacheManager().clear()
```

### Python Version Requirement
```bash
# Before: Python 3.9+
# After: Python 3.10+ (minimum)
python3.10 --version
```

---

## Version 1.1.0 (Previous Release)

### 🚀 Major Features & Improvements

#### **Enhanced API Response Models**
- **NEW**: Comprehensive data models with automatic parsing and validation
  - `GetOrganismeResponse` - Complete organization/club data with nested relationships
  - `GetCompetitionResponse` - Competition details with phases, pools, and matches
  - `GetSaisonsResponse` - Season information with active status filtering
  - `GetPouleResponse` - Pool/group data with match details
- **IMPROVED**: All API methods now return strongly-typed model objects instead of raw dictionaries
- **ADDED**: Automatic error handling for invalid API responses and malformed data

#### **Centralized Query Fields Management**
- **NEW**: `QueryFieldsManager` class for consistent field selection across all API methods
- **NEW**: Three field set levels for optimized API calls:
  - `FieldSet.BASIC` - Essential fields only (faster queries)
  - `FieldSet.DEFAULT` - Standard field set (used when fields=None)
  - `FieldSet.DETAILED` - Comprehensive field set with all nested data
- **IMPROVED**: All API methods now use default fields automatically when no fields are specified

#### **Enhanced API Client Methods**
- **IMPROVED**: `get_organisme()` - Now returns `GetOrganismeResponse` with complete club data
  - Includes members, engagements, competitions, venues, and certifications
  - Supports flexible field selection for performance optimization
- **IMPROVED**: `get_competition()` - Enhanced with proper field management and model responses
- **IMPROVED**: `get_saisons()` - Better filtering and list-based responses
- **IMPROVED**: `get_poule()` - Complete pool data with match information
- **NEW**: Automatic API response data extraction from `{"data": {...}}` wrapper format

#### **Better Error Handling & Reliability**
- **IMPROVED**: Robust error handling for API failures and invalid responses
- **ADDED**: Automatic filtering of invalid data items in list responses
- **IMPROVED**: Better handling of missing or null API responses
- **ADDED**: Type safety with proper validation of API response structure

#### **Development & Testing Improvements**
- **NEW**: Comprehensive unittest-based test suite (28 tests) with 100% pass rate
  - Core functionality testing for all client methods
  - Field selection validation
  - Error handling verification
  - Mock-based testing for reliable CI/CD
- **NEW**: Enhanced integration tests with real API validation
  - User journey scenarios testing real-world usage
  - Model validation with actual API responses
  - Performance testing with different field configurations
- **IMPROVED**: Test framework switched from pytest to unittest for better compatibility
- **IMPROVED**: Pre-commit hooks and code quality enforcement
  - Black code formatting
  - Flake8 linting with proper line length limits
  - Import sorting with isort
  - Automated trailing whitespace removal

### 🔧 Technical Improvements

#### **Code Quality & Structure**
- **IMPROVED**: All code now follows strict Python coding standards
- **IMPROVED**: Consistent type hints throughout the codebase
- **IMPROVED**: Better documentation and inline comments
- **ADDED**: Comprehensive flake8 configuration for code quality

#### **Environment & Configuration**
- **IMPROVED**: Environment variable loading with automatic `.env` file support
- **ADDED**: Better configuration examples in documentation
- **IMPROVED**: Token management and validation

### 📚 Documentation Updates

#### **README Enhancements**
- **REWRITTEN**: Complete README with modern features showcase
- **ADDED**: Comprehensive usage examples for all major features
- **ADDED**: Advanced usage patterns with field selection
- **ADDED**: API reference documentation
- **IMPROVED**: Better quick start guide with real examples
- **ADDED**: Environment configuration instructions

#### **Code Examples**
- **ADDED**: Real-world usage scenarios in integration tests
- **ADDED**: Field selection examples for performance optimization
- **ADDED**: Error handling patterns
- **ADDED**: Multi-search functionality examples

### 🐛 Bug Fixes & Stability

- **FIXED**: API response parsing issues with nested data structures
- **FIXED**: Environment variable loading in test environments
- **FIXED**: Field parameter handling in API method calls
- **FIXED**: Pre-commit hook configuration issues
- **FIXED**: Import statements and module organization
- **FIXED**: Test reliability and deterministic behavior

### ⚡ Performance Improvements

- **OPTIMIZED**: API calls with smart field selection
- **IMPROVED**: Request caching for better performance
- **OPTIMIZED**: Data parsing with efficient model conversion
- **REDUCED**: API payload sizes with targeted field queries

### 🔄 Breaking Changes

- **BREAKING**: API methods now return model objects instead of dictionaries
  - Migration: Access data via object attributes instead of dictionary keys
  - Example: `organisme.nom` instead of `organisme['nom']`
- **BREAKING**: Field management now uses centralized `QueryFieldsManager`
  - Migration: Use `QueryFieldsManager.get_*_fields()` for field lists

**Note**: These changes justify the minor version bump from v1.0.1 to v1.1.0

### 📦 Dependencies

- **MAINTAINED**: All existing dependencies remain unchanged
- **ADDED**: Enhanced support for `python-dotenv` for environment management
- **IMPROVED**: Better compatibility with Python 3.11-3.12

### 🧪 Testing

- **ADDED**: 28 comprehensive unittest-based tests covering all functionality
- **ADDED**: Integration tests with real API validation using unittest framework
- **ADDED**: Performance testing with different field configurations
- **IMPROVED**: Test framework migration from pytest to unittest for better compatibility
- **IMPROVED**: Test reliability and CI/CD integration
- **ADDED**: Pre-commit testing to ensure code quality
- **ADDED**: Tox configuration for comprehensive testing across environments

---

## Migration Guide from v1.0.x to v1.1.0

### API Response Objects
```python
# Before v2.1.0
organisme = client.get_organisme(123)
name = organisme['nom']  # Dictionary access

# After v1.1.0
organisme = client.get_organisme(123)
name = organisme.nom  # Object attribute access
```

### Field Selection
```python
# Before v2.1.0
fields = ["id", "nom", "code"]  # Manual field lists

# After v2.1.0
from ffbb_data_client.models.query_fields import QueryFieldsManager, FieldSet
fields = QueryFieldsManager.get_organisme_fields(FieldSet.BASIC)
```

### Error Handling
```python
# After v1.1.0 - Models handle errors automatically
organisme = client.get_organisme(999999)  # Non-existent ID
if organisme is None:
    print("Organization not found")
```

---

## Version 1.0.x (Previous Releases)

Previous releases focused on basic API functionality and package structure. Version 1.1.0 represents a major evolution toward a production-ready, type-safe client library with comprehensive testing and documentation.
