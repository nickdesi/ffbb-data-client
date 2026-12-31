# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.8.0] - 2026-12-31

### Added
- **Endpoint logo de club O(1)** (`assets.py`, `scripts/sync_logos.py`) : ajout de `GET/HEAD /api/v1/club/{club_ref}/logo` résolvant un ID organisme, un code club FFBB ou un UUID via l'index national `index.json` (`by_org_id` et `by_code`) embarqué dans `logos-national.tar.gz`, avec replis locaux, fallback Meilisearch *singleflight* et cache borné hit/miss.
- **Identifiant organisme adverse sur les matchs de club** (`clubs.py`) : `GET /api/v1/club/{organisme_id}/matches` expose désormais `opponentOrganismeId` (champ additif, zéro appel API supplémentaire) sur les chemins Directus, Meilisearch et archive officielle. Permet un rapprochement ID-First exact avec `/api/v1/poule/{poule_id}/classement`, y compris pour les ententes `IE - CTC` sans logo.
- **Validation des images & exemption auth** : validation Pillow avant écriture des logos dans le pack national et alignement de `FFBB_API_KEY_ALLOW_ASSETS` sur `/api/v1/club/{club_ref}/logo`.

### Fixed
- **Journalisation de repli (`sync_logos.py`)** : journalisation explicite des erreurs de repli.
- **Pipeline de release (`Dockerfile`, CI)** : récupération des tags Git lors du build Docker et redéploiement de GitHub Pages déclenché après la publication PyPI.
- **Tests (`test_sync_logos.py`)** : séparation du test PIL via `importorskip`.

### Documentation
- Documentation de `GET /api/v1/club/{id_or_code}/logo` dans le `README.md` et sur la landing page.

## [2.7.0] - 2026-12-30

### Added
- **Identifiants d'équipe sur toutes les rencontres (`meilisearch_fallback.py`, `clubs.py`)** : sans Directus, `GET /api/v1/poule/{poule_id}` expose `idEngagementEquipe1` et `idEngagementEquipe2` (vides si l'équipe n'est pas identifiée avec certitude). `GET /api/v1/club/{organisme_id}/matches` expose, quand ils sont connus, ces deux champs ainsi que `idScorencoEquipe1` et `idScorencoEquipe2`, identiques à ceux de la poule. L'équipe 1 est toujours l'équipe à domicile.

### Fixed
- **Engagements officiels des poules absentes de `ffbbserver_competitions` (`meilisearch_fallback.py`)** : sans Directus, `GET /api/v1/poule/{poule_id}` lit désormais `ffbbserver_engagements` pour ces poules (surtout des phases 2 et 3). Les classements portent l'id d'engagement et le nom FFBB au lieu d'un id interne `meili_{poule}_{n}` et du nom Score'n'co. Sans rencontre officielle dans la poule, chaque équipe Score'n'co est associée à un seul engagement, et une rencontre dont une équipe n'est pas reconnue est conservée au lieu d'être écartée.
- **Panne Score'n'co signalée (`scorenco_fallback.py`, `poules.py`, `clubs.py`)** : sans Directus, lorsque l'appel à Score'n'co échoue, `GET /api/v1/poule/{poule_id}`, son `/classement` et `GET /api/v1/club/{organisme_id}/matches` renvoient `"degraded": true` avec le cache court des réponses dégradées. Une poule vide ou un classement à zéro n'est plus mis en cache comme une réponse complète. Un club introuvable à cause de la panne n'est plus mémorisé comme inconnu pendant 30 minutes.
- **Classement calculé d'une poule (`meilisearch_fallback.py`)** : les résultats d'une équipe ne sont plus comptés sur deux lignes lorsque son nom contient celui d'une autre (`ANNECY BASKET` et `CRAN PRINGY ANNECY BASKET`, `BC LYON` et `BC LYON - 2`).
- **Cache des rencontres Score'n'co (`scorenco_fallback.py`)** : `fetch_scorenco_poule_rencontres` renvoie des copies. La route poule ne renomme plus les équipes directement dans le cache.

## [2.6.1] - 2026-12-30

### Fixed
- **Protection anti-WAF BunnyCDN (Directus, Worker, tokens, logos, Docker)** :
  - Suppression des rotations de User-Agent et des bascules d'origine sur refus WAF (`403 text/html`) dans le SDK (`http_requests_utils.py`, `retry_utils.py`, `token_manager.py`, `web_probe.py`) et dans le Cloudflare Worker (`worker.js`), avec vérification du disjoncteur après acquisition du limiteur et enregistrement immédiat avant libération.
  - Synchronisation nationale des logos (`scripts/sync_logos.py`, `sync-national-logos.yml`) : cadence plafonnée (3 req/s, séquentiel), respect de `Retry-After` sur `429`, et arrêt anticipé (code retour non nul même avec `--allow-partial`) sur refus WAF ou `429` répété/trop long afin de préserver le dernier pack publié valide.
  - Image Docker (`Dockerfile`) : sonde `HEALTHCHECK` basculée sur `/health` (liveness locale, `/health/ready` conservé pour la supervision des dépendances) et budget Directus réparti entre les 2 workers `uvicorn` (`FFBB_MAX_RPS=1.5`, `FFBB_MAX_BURST=1`, `FFBB_MAX_CONCURRENCY=1`).

## [2.6.0] - 2026-12-30

### Added
- **Identifiants d'équipe Score'n'co sur les rencontres d'une poule ([#84](https://github.com/nickdesi/ffbb-data-client/pull/84))** : `GET /api/v1/poule/{poule_id}` expose `idScorencoEquipe1` et `idScorencoEquipe2` lorsque ces identifiants sont disponibles dans le repli Score'n'co. Ils permettent de reconnaître une équipe d'une phase à l'autre sans comparer son nom.

### Fixed
- **Version OpenAPI et Docker** : `/openapi.json` indique la version du paquet installé. Un build Docker ne déduit plus sa version du dernier tag distant.
- **Synchronisation des logos** : l'origine configurée est résolue au moment de la requête.
- **Navigation mobile et tablette** : la barre de navigation ne déborde plus.

## [2.5.8] - 2026-12-29

### Fixed
- **Contournement du `403` BunnyCDN WAF sur `api.ffbb.com` (`worker.js`, `config.py`, `#83`)** : suppression des en-têtes navigateur `Referer` et `Origin` (`https://competitions.ffbb.com`) dans le Cloudflare Worker `ffbb-directus-proxy` et dans `DEFAULT_HEADERS` (qui déclenchaient désormais un `403` HTML BunnyCDN lorsqu'ils accompagnaient le User-Agent mobile Android FFBB), et ajout d'un basculement automatique du Worker vers `https://api.ffbb.app` en cas de `403` HTML sur `https://api.ffbb.com`.

## [2.5.7] - 2026-12-29

### Fixed
- **Repli complet du calendrier club en cas de blocage WAF Directus (`clubs.py`, `#83`)** : lorsque `FFBB_ENABLE_DIRECTUS=1` et que le circuit WAF Directus est ouvert ou que Directus ne renvoie aucune rencontre, `GET /api/v1/club/{organisme_id}/matches` bascule désormais sur le pipeline complet (`Meilisearch + Score'n'co + SportsRegions + Archive SQLite`) au lieu de la seule fenêtre glissante Meilisearch (qui pouvait retourner 0 rencontre en période de trêve).

### Added
- **Image Docker multi-architecture GHCR (`Dockerfile`, `publish-docker.yml`, `#82`)** : publication automatique de l'image `ghcr.io/nickdesi/ffbb-data-client` (`linux/amd64` et `linux/arm64`) avec `FFBB_ENABLE_DIRECTUS=1` par défaut.

### Docs & CI
- **OpenAPI, site & documentation** : déclaration des schémas `X-API-Key`/`Bearer` dans `/docs`, mise à jour de la landing page, FAQ, JSON-LD et `llms.txt` pour l'auto-hébergement autonome, et couverture de tests serveur étendue.

## [2.5.6] - 2026-12-22

### Added
- **Authentification optionnelle par clé API (`FFBB_API_KEY`, `middleware.py`)** : ajout d'un middleware `api_key_auth_middleware` désactivé par défaut (100 % rétrocompatible en auto-hébergement). Lorsqu'elle est configurée, toute requête `/api/*` exige `X-API-Key` ou `Authorization: Bearer <clé>` (comparaison temps constant `hmac.compare_digest`), avec support optionnel de `FFBB_API_KEY_TRUSTED_ORIGINS` (`Origin`/`Referer`) et `FFBB_API_KEY_ALLOW_ASSETS=1`.

### Changed & Docs
- **Auto-hébergement & privatisation (`README.md`, `website/index.html`)** : ajout d'un bandeau `[!IMPORTANT]` en tête de `README.md` indiquant la fin de l'instance publique ouverte, tableau de choix selon l'environnement et recentrage sur l'auto-hébergement autonome (`pip install "ffbb-data-client[server]"` + passerelle Edge).
- **Worker (`workers/ffbb-directus-proxy/wrangler.toml`)** : désactivation du sous-domaine `workers.dev` (`workers_dev = false`) au profit du domaine personnalisé uniquement.

## [2.5.5] - 2026-12-22

### Changed
- **Directus activé par défaut (`FFBB_ENABLE_DIRECTUS=1`, #80)** : `is_directus_enabled()` (`config.py`) renvoie désormais `True` par défaut lorsque `FFBB_ENABLE_DIRECTUS` n'est pas définie, et les routers serveur (`pipeline.py`, `poules.py`, `ops.py`, `clubs.py`) délèguent tous à cette source de vérité unique. Les utilisateurs bénéficient immédiatement des scores et engagements officiels temps réel sans souffrir des retards de réindexation Meilisearch, tout en conservant le repli automatique Meilisearch et l'opt-out `FFBB_ENABLE_DIRECTUS=0`.

### Fixed
- **Zéro alerte CodeQL (`server/compat.py`, `server/app.py`, `server/cache.py`, `server/routers/*`)** : rupture complète des cycles d'imports (`app` ↔ `routers` et `cache` ↔ `routers/assets` ↔ `pipeline`), ajout de `__all__` dans `server/app.py` et nettoyage des `except` vides.
- **Worker Edge Cache (`workers/ffbb-directus-proxy/worker.js`)** : mise en cache de `/items/configuration` pendant `60 s`, normalisation des paramètres de query triés (`buildNormalizedCacheKey`), TTL `/items/` à `180 s`, et suppression de la double couche `cf.cacheEverything`.

### Docs
- **Schéma d'architecture & alignement `Directus-First`** : ajout du diagramme Mermaid bout-en-bout dans `README.md` et mise à jour des badges/descriptions dans `README.md`, `website/index.html` et `website/llms-full.txt`.

## [2.5.4] - 2026-12-22

### Fixed
- **Gestion `403` Directus & BunnyCDN WAF (`pipeline.py`)** : dans `DataSourcePipeline.resolve`, les `403` Directus (saisons archivées / champs restreints sur `rencontre`, `salle`, etc.) tentent désormais d'abord le fallback Meilisearch puis renvoient un `HTTP 404` cachable (`Cache-Control: public, max-age=300, s-maxage=3600`) au lieu d'un `500` ; les blocages BunnyCDN WAF sans fallback renvoient `HTTP 503` (`Cache-Control: no-store`, `Retry-After: 30`).
- **Disjoncteur BunnyCDN WAF (`retry_utils.py`, `http_requests_utils.py`)** : désactivation de la rotation multi-User-Agent en mode proxy Cloudflare Worker (`X-FFBB-Proxy-Secret`), maintien du circuit WAF fermé pendant les sondes UA en mode direct (`bypass_waf_circuit=True`), et déduplication du log d'avertissement à 1 entrée par fenêtre de cooldown.
- **Support `HEAD /api/v1/assets/{asset_id}` (`assets.py`)** : ajout de la route `HEAD` avec `Content-Length`, `ETag`, `Cache-Control` et corps vide (plus `304` sur `If-None-Match`), éliminant les erreurs `HTTP 405`.
- **Parité `_parse_match_time` & invalidation cache logos (`clubs.py`, `assets.py`, `ops.py`)** : restauration de la parité horaire, invalidation automatique du cache mémoire logo lors d'une mise à jour fichier sur disque, exposition des tailles des caches singleflight dans `/metrics` et nettoyage des alertes CodeQL.

### Performance & Resilience
- **Cloudflare Worker Edge Cache (`workers/ffbb-directus-proxy/`)** : mise en cache réelle via `caches.default` sur Custom Domain (`ffbb-proxy.desimone.fr`) avec clé normalisée sans `Authorization`, exclusion stricte de `/items/configuration` (jetons), et propagation de `cf-cache-status`, `age` et `x-worker-cache-status`.
- **Protection `stale-if-error` (`cache.py`, routers)** : ajout de `stale-if-error=86400` (`300` sur `/lives`, `604800` sur `/assets`) sur les en-têtes `Cache-Control` publics pour servir la dernière réponse valide en cas de `5xx` amont.
- **Réduction de la dérive RAM (`app.py`, `cache.py`, `poule_archive.py`)** : purge proactive des entrées LRU expirées (`purge_expired` / `trim_runtime_caches`), bornage SQLite (`PRAGMA cache_size=-4000`, `mmap_size=0`, `PRAGMA shrink_memory`) et `malloc_trim(0)` glibc dans le watchdog mémoire avant tout recyclage `SIGTERM`.

## [2.5.3] - 2026-12-22

### Fixed
- **Fraîcheur `/api/v1/club/{id}/teams` (`clubs.py`, #79)** : interrogation prioritaire de Directus lorsque `FFBB_ENABLE_DIRECTUS=1` (avec cache singleflight 10 min `_club_teams_cache` et repli Meilisearch `DEGRADED_CACHE_CONTROL` en cas de cooldown `429` ou panne Directus), évitant de masquer les engagements récents (ex. Phase 3) absents de l'index Meilisearch.
- **Anti cache-poisoning sur les poules (`poules.py`)** : les replis Meilisearch déclenchés lors d'une panne ou d'un cooldown Directus sur `/api/v1/poule/{id}` et `/api/v1/poule/{id}/classement` ne sont plus mis en cache dans `_poule_detail_cache` / `_poule_classement_cache` et renvoient désormais `DEGRADED_CACHE_CONTROL`.
- **Double panne `DataSourcePipeline.resolve` (`pipeline.py`)** : protection par `try/except` du repli `meilisearch_fn()` dans la branche `except Exception`, garantissant une erreur HTTP 500 formatée via `_internal_error` au lieu d'une exception brute.
- **Assets & ETag (`assets.py`)** :
  - ETag calculé sur le hash SHA-256 des octets (`"{uuid}-{sha256[:12]}"`) et `Cache-Control: public, max-age=86400, stale-while-revalidate=604800` pour éviter les `304` périmés lors d'un remplacement de logo.
  - Les erreurs amont transitoires renvoient désormais `HTTP 503` (`Cache-Control: no-store`) et les rate-limits/cooldowns `HTTP 429` (`Retry-After`, `Cache-Control: no-store`) au lieu d'un faux `404`.
- **Isolation des clés de cache (`rencontres.py`, `poules.py`)** : inclusion de `DataSourcePipeline.is_directus_disabled(client)` dans les clés de cache de `/api/v1/rencontre/{id}`, `/api/v1/salle/{id}` et `/api/v1/competition/{id}`.
- **Mode proxy `TokenManager` (`token_manager.py`)** : limitation à un seul User-Agent en mode Worker Cloudflare pour éviter de multiplier les tentatives en cas de `502`/`504`.
- **CI (`mypy` & CodeQL)** : résolution des alertes de typage et CodeQL sur la suite de tests.

### Refactored
- **Découpage modulaire de `get_club_matches` (`clubs.py`)** : réduction de la fonction de 852 lignes à 138 lignes d'orchestration lisible, avec extraction de helpers purs typés (`_parse_match_time`, `_parse_team_metadata`, `_build_match_card_dict`, `_build_club_matches_response`) et de pipelines dédiés (`_get_club_matches_meilisearch`, `_try_directus_fastpath_matches`, `_collect_directus_candidate_matches`, `_build_directus_n_plus_1_match_cards`).

### Docs
- Ajout du tableau de performances et résilience dans `README.md`.

## [2.5.2] - 2026-12-21

### Performance & Resilience
- **Singleflight & caches TTL mutualisés (`cache.py`, `rencontres.py`, `poules.py`, `search.py`)** :
  - Introduction d'`AsyncSingleflightCache` (cache LRU borné + coalescing singleflight par event loop protégé par `asyncio.shield`) sur `/api/v1/salle/{id}`, `/api/v1/rencontre/{id}`, `/api/v1/poule/{id}`, `/api/v1/poule/{id}/classement`, `/api/v1/competition/{id}`, `/api/v1/saisons` et `/api/v1/lives`.
  - Exclusion stricte des réponses dégradées (`degraded` / `DEGRADED_CACHE_CONTROL`) du cache mémoire pour garantir une auto-guérison immédiate.
  - Isolation des annulations client (`asyncio.shield`) sur `_org_inflight` et `_search_inflight`.
- **Salles, Logos & Assets (`clubs.py`, `assets.py`)** :
  - Anti-stampede singleflight sur `resolve_exact_salle_address_async` avec fast-fail Meilisearch en cas de cooldown/erreur Directus, et résolution concurrente salle + logo adversaire dans `build_match_card`.
  - `/api/v1/assets/{asset_id}` : singleflight anti-doublon sur téléchargement Directus, support `ETag` / `304 Not Modified`, fast-fail sur cooldown Directus, cache RAM thread-safe porté à 512 logos.
- **Serveur HTTP & Monitoring (`middleware.py`, `ops.py`)** :
  - Ajout de `GZipMiddleware(minimum_size=1000)` pour compresser les gros payloads JSON.
  - Parallélisation des sondes Directus & Meilisearch dans `/health/ready` et lecture thread-safe des métriques de cache.
- **Cloudflare Worker (`workers/ffbb-directus-proxy/worker.js`)** :
  - Timeout amont (`AbortSignal.timeout(12000)`) avec retour propre `504`/`502` et cache Edge Cloudflare différencié par route (`/assets/` 24h, salles/saisons/compétitions 10 min, autres `/items/` 60s, lives 15s, 0s sur 403/429/5xx).

### Fixed
- **Disjoncteur WAF & TokenManager (`retry_utils.py`, `http_requests_utils.py`, `token_manager.py`)** :
  - Marquage `x-ffbb-waf-circuit: open` sur les 403 synthétiques du circuit ouvert pour empêcher le contournement par la boucle `FALLBACK_USER_AGENTS`.
  - Verrouillage strict de `TokenManager` en mode proxy/Worker (aucun repli vers `api.ffbb.com`/`bo.ffbb.com` ni `probe_ffbb_web_origins`).
  - Refresh de token asynchrone non-bloquant (`asyncio.to_thread` + verrou par event loop) dans `http_get_async`/`http_post_async`.
- **DirectusRateLimiter (`rate_limiter.py`)** : libération garantie du sémaphore en cas d'annulation (`CancelledError`/timeout) dans `acquire()`/`acquire_sync()`, et primitives `asyncio` isolées par event loop.
- **Fast-fail Directus sur les poules (`poules.py`)** : bascule immédiate sur Meilisearch/archive pendant un cooldown 429 au lieu d'attendre le timeout de 6 s.

### Refactor & Docs
- Nettoyage de code mort, mise à jour de la documentation (`README.md`, `AGENTS.md`).

## [2.5.1] - 2026-12-21

### Fixed
- **Gestion adaptative HTTP `429` & fast-fail (`rate_limiter.py`, `retry_utils.py`, `pipeline.py`, `clubs.py`)** :
  - Backoff exponentiel adaptatif avec jitter (`3,5 s → 7 s → 14 s → 28 s → 60 s`) et régulation AIMD du débit effectif (`× 0,5` à chaque `429`, plancher `0,5 req/s`, remontée progressive `+0,5 req/s` via `report_success()` sur réponses `< 500` hors `403`/`429`).
  - Helper unifié `parse_retry_after()` (secondes numériques et HTTP-date RFC 9110, plafonné à `120 s`), propagé sur `FFBBRateLimitError.retry_after`.
  - Fast-fail immédiat pendant un cooldown actif : repli Meilisearch immédiat avec `DEGRADED_CACHE_CONTROL` (`s-maxage=300`) si disponible, sinon retour **HTTP `429`** propre (`Retry-After`, `Cache-Control: no-store`) au lieu d'un faux `HTTP 500` (y compris sur les appels Directus directs dans `clubs.py`).
- **Logos locaux sur objets Directus** : application du repli local sur les dataclasses `organisme` Directus (`e574712`).

### Added
- **Badges locaux de repli** : ajout des logos ORB / Villemontais 1969 et SJBAGB (`e56d3f0`, `7bded2a`, `20532a1`).

### Chore
- **CI** : suppression des workflows de discovery obsolètes (`#78`) et formatage de `tests/unit/test_319_local_logo_fallback.py`.

## [2.5.0] - 2026-12-20

### Added
- **Relais Directus via Cloudflare Worker (`workers/ffbb-directus-proxy/`)** : ajout d'un Worker lecture seule (`GET`/`HEAD`) sécurisé par secret partagé (`X-FFBB-Proxy-Secret` comparé en temps constant) et liste blanche stricte (`/items/`, `/assets/`, `/json/`, `/server/`, `/health`) permettant de contourner définitivement le blocage BunnyCDN WAF `403` sur les IP résidentielles.
- **Support SDK `FFBB_DIRECTUS_PROXY_SECRET`** : ajout de `get_directus_proxy_headers()` et `is_directus_url()` dans `config.py`, injection automatique de `X-FFBB-Proxy-Secret` dans `ApiFFBBAppClient` et `TokenManager` (strictement scopée à `API_FFBB_BASE_URL` sans fuite vers d'autres hôtes), et masquage automatique du secret dans `SecureLogger`.
- **Pack national de logos FFBB (2 754+ logos WebP 256×256)** : synchronisation hebdomadaire hors Git via `sync-national-logos.yml` (GitHub Release `logos-national`) et chargement en tâche de fond par `ETag` dans `/app/data/logos-national`, tout en conservant la priorité aux overrides locaux de `data/logos/`.
- **Découverte de phases ultérieures (repli SportsRegions)** : détection automatique des nouvelles poules de phases suivantes pour les déploiements hors Directus (`FFBB_ENABLE_DIRECTUS=0`).

### Changed
- **Routes poules Directus-first lorsque `FFBB_ENABLE_DIRECTUS=1`** : `/api/v1/poule/{id}` et `/api/v1/poule/{id}/classement` interrogent désormais Directus officiel en priorité (classements officiels avec forfaits/pénalités et calendriers nationaux complets), avec repli automatique et silencieux sur Meilisearch + Archive SQLite + SportsRegions/Score'n'co.
- **Documentation & site web** : mise à jour de `README.md`, `AGENTS.md`, `website/index.html`, `website/llms*.txt` et `website/sitemap.xml` pour documenter l'architecture Directus via Cloudflare Worker.

### Removed
- **Suppression du fallback tiers SundayHeroes** : retrait complet de `sundayheroes_fallback.py`, de ses tests et de ses hooks dans `clubs.py` / `app.py` (zéro dépendance à une API tierce non officielle).
- **Nettoyage logos AURA** : suppression de l'ancien workflow AURA et des logos redondants désormais couverts par le pack national.

### Fixed
- **Sécurité CodeQL** : résolution des alertes `path-injection`, `cyclic-import` et `unnecessary-lambda`.
- **Garde-fou `REQUIRE_EGRESS_PROXY` & rate-limiter** : un relais personnalisé configuré via `API_FFBB_BASE_URL` est reconnu comme origine Directus pour le rate-limiter et la garde `FFBB_ENABLE_DIRECTUS=0` sans déclencher le blocage `REQUIRE_EGRESS_PROXY` réservé aux appels directs.

## [2.4.56] - 2026-12-19

### Added
- **Logos locaux** : ajout du logo officiel local de repli pour le **SCABB** et synchronisation des logos des clubs AURA (#77).

### Changed
- **Cache CDN & recherche (`/api/v1/search`)** : extension du TTL Edge de `/api/v1/search` à 1 h (`s-maxage=3600`, LRU 256 entrées / 10 min) et ajout du cache négatif sur les réponses `404` propres (`Cache-Control: public, max-age=300, s-maxage=3600`, jamais sur `5xx`/dégradé).
- **CI, sécurité & documentation** : découpage des groupes de concurrence GitHub Actions par type d'événement, allowlist `gitleaks`, suppression de la notification FFBB MCP obsolète (#75) et ajout des badges GitHub Sponsors / Ko-fi au README.

### Fixed
- **Sanctuaire `FFBB_ENABLE_DIRECTUS=0`** : application stricte sur toute la pile (jetons, assets, saisons, couche HTTP) et garde-fou sur `/api/v1/club/{organisme_id}/teams` (retourne désormais `404` mis en cache sur club introuvable et `200` `teams: []` sur club sans engagements, au lieu de retomber sur Directus en `500`).
- **Watchdog mémoire Docker multi-worker** : détection des workers `uvicorn` (`multiprocessing.spawn`) sous master PID 1 via `multiprocessing.parent_process() is not None`, rétablissant le seuil multi-worker à 300 Mo par worker (contre 500 Mo auparavant) pour éviter toute saturation de la limite cgroup de 768 MiB.
- **Métriques Prometheus (`/metrics`)** : lecture en direct des compteurs du middleware HTTP (requêtes, latences, requêtes en cours) et exposition des caches `sportsregions` / `poule_comp`.
- **Qualité & typage** : suppression d'un import `sqlite3` en double (#76) et annotation de retour `search_many` pour `mypy 2.5`.

## [2.4.55] - 2026-12-11

### Changed
- **Cache CDN de l’API REST** : TTL adapté aux créneaux de match en heure de Paris, cache de 6 h pour les fiches et listes d’équipes, et de 5 min pour les poules et classements signalés comme dégradés.
- **Recherche REST** : `q` est accepté en plus de `query` ; la recherche est bornée, mise en cache et ne renvoie plus l’index RSS. La recherche SDK historique sans limite conserve son comportement.

### Fixed
- **Cache HTTP asynchrone** : les verrous SQLite ne font plus remonter une erreur HTTP 500 depuis le cache ; la surcharge Hishel respecte la signature de la classe de base.

## [2.4.54] - 2026-12-09

### Changed
- **Documentation** : réorganisation du README autour de l’API publique du SDK.

## [2.4.53] - 2026-12-04

### Changed
- **Observabilité `/health/ready` (`api.py`)** : expose `runtime` (`pid`, `rss_mb`, `sportsregions_cache`, `poule_comp_cache`) et évite tout appel Directus quand `FFBB_ENABLE_DIRECTUS=0` (`checks.directus = "disabled"`).
- **CI/CD orientée production (`.github/workflows/`)** : désactivation des crons automatiques obsolètes sur Directus (`update-ffbb-api-discovery.yml`, `keep-ffbb-api-discovery-alive.yml` en `workflow_dispatch` uniquement) et ajout de `prod-health-smoke.yml` sur les endpoints live de `https://ffbb-api.desimone.fr`.
- **Documentation (`AGENTS.md`, `tools/update_agents_md.py`)** : alignement sur la pile réelle Meilisearch-First + SportsRegions + Archive SQLite + Score'n'co.

## [2.4.52] - 2026-12-04

### Fixed
- **Zéro coupure `HTTP 521` lors du recyclage Uvicorn (`Dockerfile`, `api.py`)** : passage en mode 2 workers (`--workers 2 --limit-max-requests 5000 --limit-max-requests-jitter 500`) avec seuils watchdog mémoire adaptés par worker (`300 Mo` par défaut en mode multi-worker), afin qu'un recyclage de worker ne coupe jamais le conteneur Swarm pendant les rafales de requêtes.
- **Cache SportsRegions borné (`helpers/meilisearch_fallback.py`)** : `_SPORTSREGIONS_CACHE` converti en `OrderedDict` borné à 512 poules (`_set_sportsregions_cache`) pour éviter toute croissance mémoire non bornée.
- **La FFBB fait foi sur les noms d'équipe** (`/api/v1/poule/{id}`, `/api/v1/poule/{id}/classement`, `/api/v1/club/{id}/matches`) : Score'n'co n'est plus qu'une source d'enrichissement (horaires, salles, scores). Sur `/api/v1/club/{id}/matches`, les journées hors fenêtre Meilisearch sont désormais peuplées d'abord depuis SportsRegions et l'archive SQLite officielle (noms FFBB) avant enrichissement Score'n'co, et les doublons à libellé Score'n'co aberrant (`U11 M1` face à `US ISSOIRE - 1`) sont fusionnés sur le créneau officiel. Sur `/api/v1/poule/{id}`, les rencontres Score'n'co sans équivalent FFBB prennent le nom officiel appris (ou celui de l'engagement), sont écartées si une équipe reste sans nom FFBB et ne sont plus archivées en SQLite.
- **Horaires FFBB disponibles à l'avance et confirmés** (`/api/v1/poule/{id}`, `/api/v1/club/{id}/matches`) : le calendrier Score'n'co (partenaire FFBB) est désormais interrogé de J-14 à la fin de la saison, avec pagination (> 400 rencontres), au lieu de la seule fenêtre glissante Meilisearch (~J+7). Les clubs dont le libellé FFBB diffère du nom Score'n'co sont résolus via leurs poules d'engagement (`ORCHESIEN B C` → `BC Orchies`), et les rencontres déjà connues hors fenêtre remontent avec leur horaire et leur salle (ex. J6 2026-12-12 18:00, 2027-01-17 09:00).
- **Doublons FFBB ↔ Score'n'co dans `/api/v1/poule/{id}`** : les libellés d'engagement FFBB (`IE - CTC NORD PUY DE DOME - MOZAC VOLVIC BASKET`, `JEANNE D'ARC DE VICHY - 2`, `LE MANS C.S.S.G. - 3`) sont maintenant rapprochés des noms courts Score'n'co (sigles recollés, tokens discriminants, garde sur les numéros d'équipe). Fini les rencontres dupliquées à `T00:00:00` sans horaire ; l'identifiant officiel FFBB est conservé et enrichi.
- **Enrichissement club sans doublon ni mauvaise heure** : le repli « même adversaire » de `/api/v1/club/{id}/matches` ne fusionne que si la carte n'a pas d'horaire ou si les deux horaires sont connus et identiques. Deux équipes du club contre le même adversaire à des heures différentes ne sont plus confondues, tandis qu'une numérotation Score'n'co différente de la FFBB (`- 3` vs `- 2`) reste enrichie sans doublon ; une heure Score'n'co absente n'entraîne plus le transfert de salle, score ou statut à une carte déjà datée.
- **Résolution club Score'n'co** : cache négatif corrigé (une résolution par poules d'engagement reste possible après un premier échec par nom), et un échec/troncature de pagination ne remplace plus un cache complet par un résultat partiel.
- **Test CI** `test_poule_unavailable_is_flagged_and_not_cached` : isolation Meilisearch (le test interrogeait le vrai index au lieu de mocker le fallback), qui échouait sur `degraded` absent.
- **Recherche par sigle de club** (`/api/v1/search`) : suppression des alias codés en dur qui cassaient certaines recherches (`ASVEL` → « LDLC ASVEL » ne renvoyait rien). Les sigles sont désormais résolus à partir des initiales des noms officiels FFBB (`JAV` → Jeanne d'Arc de Vichy, `SCBA`, `SQBB`, `EBPLO`, `J.L.B`…), via un index construit depuis Meilisearch et rafraîchi toutes les 24 h (`helpers/club_acronyms.py`).

## [2.4.41] - 2026-10-30

### Resilience & WAF Bypass (Mobile App Discovery)
- **User-Agents mobiles officiels FFBB** : Intégration des User-Agents authentiques issus du reverse-engineering de l'application officielle FFBB React Native (moteur Hermes) :
  - Android : `FFBB/1.6.7.42 Dalvik/2.1.0 (Linux; U; Android 5.1.1; Android SDK built for x86 Build/LMY48X)` (par défaut)
  - iOS : `FFBB/1.6.4.176 CFNetwork/897.15 Darwin/17.5.0 (iPhone/6s iOS/11.3)`
  - Safari iOS : `Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15`
- **Rotation ciblée `FALLBACK_USER_AGENTS` & réarmement du disjoncteur** :
  - Réintroduction de la boucle de fallback automatique sur `FALLBACK_USER_AGENTS` dans `http_get`, `http_post`, `http_get_async` et `http_post_async` lors d'un code HTTP 403 HTML BunnyCDN.
  - Ajout de `reset_host_waf_block(url_or_host)` permettant d'essayer chirurgicalement chaque User-Agent candidat sans que le premier échec ne verrouille immédiatement le disjoncteur pour 600s.
  - Prise en charge dans `TokenManager._fetch_configuration` pour tenter l'ensemble des User-Agents mobiles officiels avant de basculer sur les jetons résilients par défaut.

## [2.4.40] - 2026-10-24

### Resilience (BunnyCDN WAF)
- **Disjoncteur WAF par hôte** : un 403 BunnyCDN coupe l'hôte pendant `FFBB_WAF_COOLDOWN_SECONDS` (600 s par défaut). Les appels suivants échouent instantanément sans requête réseau, puis l'hôte est sondé à nouveau après le délai.
- **Suppression de la rotation de User-Agent et du retry sur 403** : mesuré sans effet (5 User-Agents bloqués, même authentifiés), ils multipliaient les requêtes. `FALLBACK_USER_AGENTS` est retiré de `config`.
- **Pas de rafraîchissement de token sur un 403 WAF** (le token n'est pas en cause).
- **Fallback Meilisearch exact** (`helpers/meilisearch_fallback.py`) : organisme par `id`, engagements par `codeClub`, rencontres filtrées par code club. Corrige l'ancien fallback qui renvoyait des matchs d'autres clubs (recherche floue) avec compétition et salle vides.
- **Fallback organisme/engagements et saison active** lorsque Directus est bloqué ; jetons de secours quand `/items/configuration` est inaccessible.

### API REST
- `GET /api/v1/club/{id}/matches` : filtre `date_from`/`date_to` ; en mode dégradé, en-tête `X-FFBB-Data-Source: meilisearch-window` (l'index ne couvre qu'une fenêtre glissante).
- `GET /api/v1/poule/{id}` et `/classement` : `degraded: true` et `Cache-Control: no-store` quand la donnée est indisponible, au lieu d'un vide présenté comme réel.
- `/health/ready` : `directus: waf_blocked` ; `/metrics` : `ffbb_upstream_waf_blocked_seconds{host=...}`.

## [2.4.39] - 2026-10-14

### Features & Discovery
- **Live Next.js Bundle Probing**: Ajout du module `web_probe.py` (`probe_ffbb_web_origins`) pour inspecter automatiquement les bundles Next.js de `https://www.ffbb.com` et auto-découvrir les URLs Directus, Meilisearch et statics en production.
- **Discovery Artefacts Refresh**: Actualisation complète des définitions d'endpoints et types depuis `bo.ffbb.com`.

### Security & Hardening (CodeQL)
- **Elimination of Cyclic Imports (CodeQL #19)**: Rupture du cycle d'importation entre `helpers.http_requests_utils` et `utils.token_manager` en réutilisant `_is_bunnycdn_block` de `utils.retry_utils`.
- **Defensive Error Handling (CodeQL #66 & #67)**: Ajout de commentaires explicatifs documentant l'ignorance intentionnelle d'exceptions sur payloads partiels ou mocks dans `_is_bunnycdn_block`.
- **Directus Origin Invariant**: Retrait définitif du fallback résiduel `https://api.ffbb.app/` dans `TokenManager._fetch_configuration`.

### Documentation & Website
- **Website Metadata Alignment**: Synchronisation de `softwareVersion` et des liens PyPI vers la version `v2.4.38` sur le site officiel.


## [2.4.37] - 2026-10-13

### Architecture & Resilience (Directus Production bo.ffbb.com & Multi-Mirror Failover)
- **Directus bo.ffbb.com Migration**: Bascule de l'origine Directus par defaut de `https://api.ffbb.app/` vers `https://bo.ffbb.com/` (et fallback miroir `https://bo.ffbb.app/`), eliminant definitivement le blocage HTTP 403 Forbidden cause par le verrouillage CDN de l'ancienne pullzone BunnyCDN (5204911).
- **Multi-Mirror Dynamic Failover**: Mecanisme de fallback automatique entre serveurs miroirs en cas d'indisponibilite ou d'erreur reseau temporaire.
- **Environment Variables Overrides**: Prise en compte de `API_FFBB_BASE_URL` et `FFBB_USER_AGENT` pour surcharger la configuration reseau sans modifier le code client.
- **Sync & Async Transport Parity**: Alignement rigoureux des transports `httpx.Client` et `httpx.AsyncClient` sur la configuration proxy d'environnement (`HTTP_PROXY`, `HTTPS_PROXY`).


## [2.4.35] - 2026-10-10

### Fixes & Resilience (BunnyCDN WAF Fallback & Async Retries)
- **Async BunnyCDN UA Fallback**: Alignement de `http_get_async` et `http_post_async` sur le parcours synchrone avec bascule automatique sur `FALLBACK_USER_AGENTS` lors de blocages HTTP 403 HTML BunnyCDN.
- **Selective 403 Retries**: Ajout du statut 403 a `retry_on_status_codes` avec distinction stricte entre blocages WAF CDN (HTML) et erreurs applicatives Directus (JSON).

## [2.4.25] - 2026-09-17

### Features & Parity
- **SDK Search Async Parity**: Standardisation de toutes les méthodes de recherche asynchrones (`search_organismes_async`, `search_competitions_async`, `search_pratiques_async`, `search_salles_async`, `search_terrains_async`, `search_tournois_async`, `search_engagements_async`, `search_formations_async`) avec support complet de `filter`, `sort` et `limit` (pagination).
- **FastAPI Prometheus Monitoring**: Ajout d'un middleware de métriques et de l'endpoint `/metrics` officiel Prometheus pour le monitoring de la latence (histogram), du débit de requêtes, des jauges de requêtes en cours et de l'état des caches mémoires.

## [2.4.6] - 2026-08-29

### Performance & Modern Standards (FastAPI Lifespan)
- **FastAPI Lifespan Context Manager**: Gestion propre du cycle de vie startup/shutdown avec fermeture asynchrone des sockets HTTP et pools de connexions lors de l'arrêt du serveur REST.

## [2.4.5] - 2026-08-29

### Security & Hardening (CodeQL / SSRF Pipeline Unification)
- **SSRF Elimination (CWE-918)**: Unification de l'ensemble des requêtes HTTP (sync & async) au travers de `make_http_request_with_retry` et élimination des appels directs non encapsulés à `session.get()` / `session.post()`.

## [2.4.4] - 2026-08-29

### Security & Hardening (CodeQL / SSRF Resolution)
- **SSRF Elimination (CWE-918)**: Découpage et reconstruction sûre des composants d'URL (`scheme`, `netloc`, `path`, `query`) pour casser le graphe de propagation de données non fiables dans `http_requests_utils.py` et `retry_utils.py`.

## [2.4.3] - 2026-08-29

### Security & Hardening (CodeQL / CWE-117 & CWE-918)
- **Log Injection (CWE-117)**: Neutralisation stricte des séquences CRLF dans `secure_logging.py` et assainissement des messages et arguments avant passage au logger standard.
- **SSRF Hardening (CWE-918)**: Validation stricte des protocoles (HTTP/HTTPS) et des cibles URL dans `http_requests_utils.py` et `retry_utils.py`.
- **FastAPI Input Validation**: Validation des bornes et expressions régulières des paramètres d'URL (IDs organismes et poules) dans `api.py`.
- **Explanatory Fallbacks**: Documentation explicite des clauses `except` de fallback dans `api.py` et `normalization.py`.

## [2.4.2] - 2026-08-29

### Security & Hardening (CodeQL / CWE-117 & CWE-918)
- **Log Injection (CWE-117)**: Neutralisation des injections de logs par assainissement des sauts de ligne (CRLF) dans `secure_logging.py`.
- **SSRF Hardening (CWE-918)**: Validation stricte des protocoles (HTTP/HTTPS) et des domaines cibles dans `http_requests_utils.py`.
- **CodeQL Empty Excepts**: Ajout de commentaires explicatifs documentés dans les blocs `except` de `api.py` et `normalization.py`.

## [2.4.1] - 2026-08-29

### Fixed
- **CI / Linters & Typage**: Correction des erreurs de typage MyPy/Pyright dans `api.py`, découpage des lignes d'expressions régulières dans `normalization.py` et configuration des extras de typage.

## [2.4.0] - 2026-08-29

### Added
- **Serveur FastAPI & REST API**: Serveur FastAPI intégré avec support CORS, documentation OpenAPI/Swagger et routes optimisées pour les matchs de clubs.
- **Résolution d'adresses précises des salles**: Résolution automatique de l'adresse de voirie exacte des gymnases pour l'ensemble des rencontres (domicile & extérieur).
- **Gestion du cycle de vie async (`aclose`)**: Support natif de la fermeture asynchrone des sessions et mutualisation des pools de connexions HTTP.

### Fixed & Maintenance
- **Imports des modèles**: Correction des chemins d'accès aux modèles `CategorieType` et `Niveau`.
- **Conventions d'architecture**: Documentation des règles d'immutabilité des packages PyPI et des directives d'imports de modèles dans `AGENTS.md`.

## [2.3.4] - 2026-08-19

### Fixed
- **Security**: Masquage complet des tokens d'authentification dans les messages et arguments de formatage de logs (`CWE-532` / alertes CodeQL).
- **Directus 403**: Retrait du champ `nom` obsolète dans `SaisonFields` pour prévenir les erreurs de permissions sur l'endpoint des saisons.

### Added & Changed
- **Website & Documentation**: Refonte de la landing page avec design spatial et support mobile 100% responsive (tiroir de navigation hamburger, protection contre le CSS grid blowout, typographie fluide).
- **PyPI & Docs**: Correction des liens relatifs dans le README pour un affichage propre sur PyPI.


## [2.3.3] - 2026-08-10

### Added
- **Recherche parallèle**: `search_many` / `search_many_async` exécutent plusieurs recherches Meilisearch indépendantes concurrentement (`asyncio.gather`) et renvoient les résultats dans l'ordre. Chaque `SearchSpec` est dispatché vers la méthode `search_multiple_<resource>_async` correspondante.
- **Keepalive CI**: nouveau workflow `keep-ffbb-api-discovery-alive` garantissant une exécution quotidienne de la discovery automatique des artefacts API (relance si aucun run depuis 22 h).
- **Unit tests** pour le script de discovery FFBB API (`scripts/discover_endpoints.py`).

### Changed
- **Performance**: `recursive_smart_multi_search` / `recursive_smart_multi_search_async`
  exécutent désormais la pagination Meilisearch en **parallèle** (lots de 10 pages,
  `asyncio.gather` en async / `ThreadPoolExecutor` en sync) au lieu d'enchaîner les
  allers-retours réseau un par un — divisant la latence de pagination par le nombre de pages.
- Les requêtes de pagination sont désormais **clonées** (`dataclasses.replace`) au lieu de
  muter les objets `MultiSearchQuery` du caller, supprimant une fuite d'état entre appels.
- **Refactor**: `api_ffbb_app_client.py` découpé en mixins (2408 → 113 lignes).
- **Performance**: réutilisation des connexions HTTP, wheel allégée et déduplication des recherches Meilisearch.
- **CI**: migration du AI PR reviewer (`.js` → `.cjs`), pagination et retry; simplification de la résolution de conflits de PR.

### Fixed
- Incohérences de la codebase : collision `HitType`, imports `_models` dépréciés remplacés par les sous-modules directs.
- CI : exécution uniquement de l'environnement tox correspondant à la matrice dans le job de test.
- Alertes CodeQL (imports) et ordre d'imports isort dans `http_requests_utils`.

## [2.3.2] - 2026-06-13

### Fixed
- Résolution du cycle d'imports du token manager et alignement des fichiers d'outillage (`fix: resolve token manager import cycle and sync tooling files`).
- Alertes CodeQL (imports et `empty-except`).
- Corrections pre-commit appliquées pour passer la CI.

## [2.3.1] - 2026-06-13

### Added
- **AI Pull Request Reviewer**: workflow d'analyse automatique des PR (analyse statique, commentaires automatiques, résolution de conflits `bolt.md`).

### Changed
- **Performance**: suppression de `TypeAdapter` de Pydantic au profit des parseurs natifs; optimisation de la réutilisation des connexions HTTP et du cache warming parallèle.
- **CI**: cache pip et tox dans la pipeline GitHub Actions; opt-in Node.js 24 pour toutes les actions JavaScript; upgrade `actions/checkout` (4→6), `actions/setup-node` (4→6), `upload-artifact`/`download-artifact` (v7/v8), `github/codeql-action` (4.35.5→4.36.x); permission `workflows: write` ajoutée puis revertée sur `release-after-discovery-merge`.

### Fixed
- Alertes de code scanning (`md5`, variables globales inutilisées, faux positifs Ruff S105).
- Cycle d'imports entre `token_manager` et `http_requests_utils`.
- Ordre d'imports (isort) et corrections flake8 pour le pre-commit de mise à jour des artefacts.

## [2.3.0] - 2026-05-24

### Added
- **API Schema Drift Detection**: Automated detection of changes inside Directus OpenAPI schemas (added/removed/modified properties, nested types, and nullability changes)
- **Meilisearch Attributes Drift Detection**: Automated detection of changes inside Meilisearch index schemas (`sampleKeys`) with robust sampling over 20 hits
- **CI/CD Pull Request Automation**: Pre-commit hooks and GitHub Actions workflow automatically open a Pull Request when any API property or index drift is detected
- Detailed Schema Drift reporting in `data/api_update_summary.md` and `report["drift"]` payload

### Fixed
- Robust Meilisearch sampling: index keys are now aggregated across 20 hits instead of 1, preventing false positives on optional null fields
- Pre-commit & flake8 E501 line too long violations in `tools/update_agents_md.py`
- Formatted `AGENTS.md` spacing and line wrapping for flawless agent ingestion

## [2.2.0] - 2026-05-17

### Changed
- **REFACTOR**: `FFBBDataClient` (2865 → 272 lines) split into modular facades — `_RestFacade` (1592 lines) and `_SearchFacade` (1020 lines)
- Public API remains 100% backward-compatible — all 167 methods accessible directly on `FFBBDataClient`
- `check_wrapper_parity.py` updated to scan facade files in addition to the main client

### Added
- `pytest_asyncio_mode = "auto"` in `pyproject.toml` for pytest-asyncio compatibility
- `isolated_build = True` in `tox.ini` for proper PEP 517 builds

### Fixed
- `CacheManager` docstring corrected — Redis backend marked as "planned" (not implemented)
- `readme_renderer[md]` moved from `install_requires` to `testing` extras (build-time only dependency)

### Removed
- Orphaned `src/ffbb_api_client_v3/` directory (residual from v2.1.0 cleanup)
- Orphaned `.coverage` file at project root
- `benchmark_search_organisme.py` moved from root to `scripts/`

## [2.1.0] - 2026-05-17

### Changed
- **BREAKING (internal)**: Sync methods now delegate to async counterparts via `_run_async()` helper, eliminating ~604 lines of duplication
- Sync and async share a single source of truth — async methods are canonical
- `ThreadPoolExecutor` fallback handles nested event loops gracefully

### Added
- **NEW**: Pre-push hook for type-check (mypy + pyright) — catches type errors before push
- **NEW**: CodeQL security scanning in CI
- **NEW**: Dependabot for automated dependency updates (GitHub Actions + pip)
- **NEW**: `SECURITY.md` security policy

### Fixed
- SQLite cache concurrency: sync uses `http_cache.db`, async uses `http_cache_async.db` (prevents `database is locked`)
- CI type check failures with proper generic typing for `_run_async(coro: Awaitable[T]) -> T`
- `FFBBDataClient` wrapper parity — added 8 missing async method delegations

### Removed
- Dead `invalidate_pattern()` from `CacheManager` and related tests
- `ffbb_api_client_v3` shim, dead scripts, and backward-compat alias

### Security
- CI supply chain hardened with pinned action versions and trusted publishers

## [2.0.2] - 2026-05-17

### Changed
- README version updated to v2.0.2

## [1.6.1] - 2026-04-29

### Changed
- Migrated test suite from `requests` to `httpx` to align with the core project dependencies.

### Fixed
- Fixed bug in `FFBBDataClient.multi_search` that could improperly mutate optional arguments when initialized as `None`.
- Fixed CI formatting errors and resolved Coveralls code coverage report upload issues by correcting `.coveragerc` path omission rules.

## [1.6.0] - 2026-04-24

### Added
- **NEW**: `get_configuration()` / `get_configuration_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `list_competitions()` / `list_competitions_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_competitions_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_organismes_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_pratiques_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_salles_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_terrains_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_tournois_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_engagements_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: `search_multiple_formations_async()` exposed in `FFBBDataClient` wrapper
- **NEW**: GitHub Actions workflow `check_wrapper_parity.yml` — automated weekly CI check (every Monday 06:00 UTC) that fails if any public method from inner clients is missing from the wrapper
- **NEW**: `.github/scripts/check_wrapper_parity.py` — AST-based parity script with `@property` exclusion and GitHub Step Summary output

### Fixed
- Wrapper `FFBBDataClient` was silently missing 10 methods previously only accessible via inner clients directly

## [1.5.5] - 2026-04-20

### Added
- **NEW**: SEO-optimized landing page, `sitemap.xml`, `robots.txt` and updated `og:url`
- **NEW**: Added test coverage for `result_from_list` exceptions and `get_classement` delegation

### Changed
- **PERFORMANCE**: Pre-compile regex patterns and optimize SENIOR category deduction in `NiveauExtractor`
- **PERFORMANCE**: Replace O(n²) list operations with O(n) comprehensions in `filter_result` (`MultiSearchQuery`)
- **PERFORMANCE**: Optimize URL parameter encoding and datetime parsing
- Extracted normalization logic from `RencontresHit.__post_init__`
- Rewrote README with PAS framework and content strategy

### Fixed
- Error path in `OrganismesHit.from_dict`
- Trailing whitespace and end-of-file formatting
- CI action failures related to date validation

## [1.5.0] - 2026-04-04

### Added
- **NEW**: `search_engagements` / `search_formations` — two new Meilisearch search methods (sync + async) covering the `ffbbserver_engagements` and `ffbbserver_formations` indexes
- **NEW**: `EngagementsHit`, `FormationsHit`, `FormationSession` models with full field mapping
- **NEW**: `EngagementsMultiSearchQuery`, `FormationsMultiSearchQuery` query classes
- **NEW**: `EngagementsMultiSearchResult`, `FormationsMultiSearchResult` result types
- **NEW**: Facet distribution and stats classes for engagements and formations
- **NEW**: `filter`, `sort`, and `limit` parameters on all `search_*` and `search_multiple_*` methods (Meilisearch native filtering)
- **NEW**: Unit tests for search_engagements, search_formations, filter/sort/limit params (`test_v2_backport_search.py`, `test_123_v2_backport.py`)

### Changed
- `QueryFieldsManager` now inherits from `ABC` with abstract `get_fields()` method
- `FieldSet.BASIC` and `FieldSet.DETAILED` are now aliases for `FieldSet.DEFAULT` (simplified to a single field set)
- `generate_queries()` in `multi_search_query_helper.py` now includes engagements and formations (9 indexes total)

## [1.4.0] - 2026-04-03

### Added
- **NEW**: Sync with upstream v1.4.0 model updates (`organisme_fields`, `team_ranking`, `commune`)

### Improved
- **PERFORMANCE**: Improved async session reuse and HTTP robustness in the main client
- Enhanced data conversion utilities (`converter_utils`) to safely handle edge cases
- Better HTTP fallback logic and session management

### Fixed
- Cherry-picked critical fixes from upstream for Data Models to prevent deserialization errors on null/missing fields
- Type mismatches and formatting edge cases affecting data ingestion

## [1.2.0] - 2025-02-05

### Added
- **NEW**: `TokenManager` class for automatic token resolution
  - Fetches tokens from environment variables or FFBB API
  - Uses HTTP-level caching via `CacheManager` for configuration requests
  - `FFBBTokens` dataclass for type-safe token handling
- **NEW**: Centralized configuration module (`config.py`)
  - `API_FFBB_BASE_URL`, `MEILISEARCH_BASE_URL` constants
  - `DEFAULT_USER_AGENT` constant
  - `ENV_API_TOKEN`, `ENV_MEILISEARCH_TOKEN` environment variable names
  - API endpoint path constants (`ENDPOINT_CONFIGURATION`, `ENDPOINT_LIVES`, etc.)
  - Meilisearch endpoint path constants (`MEILISEARCH_ENDPOINT_MULTI_SEARCH`)
- New tests: `test_019_config.py`, `test_020_token_manager.py`

### Changed
- **BREAKING**: `TokenManager.get_tokens()` signature changed: `use_cache` parameter replaced by `cache_config`
- API clients now use centralized endpoint constants from `config.py`
- Simplified Quick Start examples using TokenManager
- Updated all example scripts to demonstrate TokenManager usage

### Removed
- `TokenManager.clear_cache()` method (use `get_cache_manager().clear()` instead)
- `TokenManager._cached_tokens` class variable (HTTP caching is now used)

### Improved
- No more manual token management required for basic usage
- Environment variable handling is now optional (tokens can be auto-fetched)

## [1.1.1] - 2025-09-16

### Fixed
- Fixed flake8 line length errors that prevented CI workflow from completing
- Updated maximum line length configuration to be compatible with Black formatting
- Improved code formatting consistency across the codebase

## [1.1.0] - 2025-09-16

### Added
- Comprehensive data models with automatic validation (`GetOrganismeResponse`, `GetCompetitionResponse`, `GetSaisonsResponse`, `GetPouleResponse`)
- Centralized query fields management with `QueryFieldsManager` and `FieldSet` enums
- 28 comprehensive unit tests with 100% pass rate
- Enhanced integration tests with real API validation
- Automatic environment variable loading from `.env` files
- Pre-commit hooks for code quality enforcement (Black, Flake8, isort)
- Advanced usage examples in documentation
- API reference documentation
- **NEW**: Team ranking analysis example (`examples/team_ranking_analysis.py`)
- **NEW**: Input validation utilities with secure token handling
- **NEW**: Retry mechanisms with exponential backoff for improved reliability
- **NEW**: Caching system for performance optimization

### Changed
- **BREAKING**: API methods now return strongly-typed model objects instead of dictionaries
- **BREAKING**: Field management now uses centralized `QueryFieldsManager` class
- All API methods use default fields automatically when fields parameter is None
- Improved error handling with automatic invalid data filtering
- Enhanced documentation with comprehensive examples
- Better API response parsing with `{"data": {...}}` wrapper handling
- **SECURITY**: Enhanced secure token logging and validation
- **PERFORMANCE**: Modernized Python code to use Python 3.9+ features (union operators, improved type hints)
- **QUALITY**: Applied comprehensive code formatting (Black, isort, pyupgrade) and linting (flake8)

### Fixed
- API response parsing issues with nested data structures
- Environment variable loading in test environments
- **CLEANUP**: Removed development scripts, temporary files, and redundant documentation
- **CONSISTENCY**: Consolidated CHANGELOG files (removed duplicate .rst version)

### Removed
- Temporary development scripts (`analyze_senas_ranking.py`, `find_pelissanne_*.py`, etc.)
- Cache files and temporary directories (`http_cache/`, `http_cache.db`, etc.)
- Redundant documentation files (Pelissanne analysis docs, duplicate parameters files)
- Duplicate CHANGELOG.rst file in favor of unified CHANGELOG.md

## [1.0.1] - 2025-08-12

### Added
- Basic integration tests and enhanced testing framework
- Improved API client functionality

### Fixed
- Various bug fixes and stability improvements

## [1.0.0.1] - Previous Release

### Added
- Basic FFBB API client functionality
- Search capabilities across multiple resource types
- Request caching support
- Meilisearch integration for search functionality
- Multi-search across all resource types

### Features
- Access to FFBB API endpoints (competitions, organismes, lives, etc.)
- Search functionality for clubs, competitions, matches, venues
- Basic data models and response handling
- PyScaffold-based project structure
- Apache 2.0 licensing

---

## Migration Guide

### From v1.0.x to v1.1.0

**API Response Changes:**
```python
# Before
organisme = client.get_organisme(123)
name = organisme['nom']  # Dictionary access

# After
organisme = client.get_organisme(123)
name = organisme.nom  # Object attribute access
```

**Field Selection:**
```python
# Before
fields = ["id", "nom", "code"]

# After
from ffbb_data_client.models.query_fields import QueryFieldsManager, FieldSet
fields = QueryFieldsManager.get_organisme_fields(FieldSet.BASIC)
```

**Error Handling:**
```python
# After - Automatic error handling
organisme = client.get_organisme(999999)
if organisme is None:
    print("Organization not found or error occurred")
```

[Unreleased]: https://github.com/nickdesi/ffbb-data-client/compare/v2.8.0...master
[2.8.0]: https://github.com/nickdesi/ffbb-data-client/compare/v2.7.0...v2.8.0
[2.7.0]: https://github.com/nickdesi/ffbb-data-client/compare/v2.6.1...v2.7.0
[2.6.1]: https://github.com/nickdesi/ffbb-data-client/compare/v2.6.0...v2.6.1
[2.6.0]: https://github.com/nickdesi/ffbb-data-client/compare/v2.5.8...v2.6.0
[2.3.3]: https://github.com/nickdesi/ffbb-data-client/compare/v2.3.2...v2.3.3
[2.3.2]: https://github.com/nickdesi/ffbb-data-client/compare/v2.3.1...v2.3.2
[2.3.1]: https://github.com/nickdesi/ffbb-data-client/compare/v2.3.0...v2.3.1
[2.3.0]: https://github.com/nickdesi/ffbb-data-client/compare/v2.2.0...v2.3.0
[2.2.0]: https://github.com/nickdesi/ffbb-data-client/compare/v2.1.0...v2.2.0
