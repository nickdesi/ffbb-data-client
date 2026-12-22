<div align="center">

<img src="website/assets/logo.webp" alt="FFBB Data Client" width="140" />

# FFBB Data Client

**SDK Python typé, avec interfaces synchrone et asynchrone, pour les données publiques de la Fédération Française de BasketBall**

[![PyPI](https://img.shields.io/pypi/v/ffbb-data-client?style=for-the-badge&color=ff6b00&logo=python&logoColor=white)](https://pypi.org/project/ffbb-data-client/)
[![Python](https://img.shields.io/pypi/pyversions/ffbb-data-client?style=for-the-badge&logo=python&logoColor=white&color=238636)](https://pypi.org/project/ffbb-data-client/)
[![CI](https://github.com/nickdesi/ffbb-data-client/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/nickdesi/ffbb-data-client/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg?style=for-the-badge)](LICENSE.txt)
[![GitHub Sponsors](https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-EA4AAA?style=for-the-badge&logo=githubsponsors&logoColor=white)](https://github.com/sponsors/nickdesi)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-Soutenir-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/nickdesi)

[Documentation](https://ffbb-api.desimone.fr/docs) · [API publique](https://ffbb-api.desimone.fr/) · [Exemples](examples/) · [Changelog](CHANGELOG.md)

</div>

---

## Présentation

`ffbb-data-client` fournit une interface Python unique pour rechercher et consulter les données FFBB :

- clubs et organismes ;
- compétitions, engagements et poules ;
- rencontres, calendriers, résultats et classements ;
- salles, terrains et tournois 3x3 ;
- matchs en direct ;
- recherches géographiques et recherche globale Meilisearch ;
- API REST FastAPI optionnelle ;
- interfaces synchrones et asynchrones ;
- objets Python typés pour les réponses publiques ;
- résolution automatique des jetons publics ;
- cache HTTP avec Hishel.

Depuis la version `2.4.53`, les recherches principales utilisent Meilisearch en priorité par défaut en local (`FFBB_ENABLE_DIRECTUS=0`) afin d’éviter les réponses BunnyCDN WAF `403`. En production (`https://ffbb-api.desimone.fr`), Directus est activé via le relais lecture seule **Cloudflare Worker** (`workers/ffbb-directus-proxy/`, `FFBB_ENABLE_DIRECTUS=1` + `API_FFBB_BASE_URL` + `FFBB_DIRECTUS_PROXY_SECRET`) avec repli automatique sur Meilisearch.

## Installation

Python 3.10 ou supérieur est requis.

```bash
pip install ffbb-data-client
```

Avec l’API REST FastAPI embarquée :

```bash
pip install "ffbb-data-client[server]"
```

Pour le développement :

```bash
pip install -e ".[testing]"
```

## Démarrage rapide

```python
from ffbb_data_client import FFBBDataClient

client = FFBBDataClient.create()

clubs = client.search_organismes("Lyon", limit=5)

if clubs:
    for club in clubs.hits or []:
        commune = club.commune
        print(
            club.nom,
            club.id,
            commune.code_postal if commune else None,
            commune.libelle if commune else None,
        )
```

La création du client résout automatiquement les jetons nécessaires via `TokenManager`. Aucun jeton n’est à fournir pour l’usage standard.

## Recherche de clubs

```python
result = client.search_organismes(
    "Clermont",
    filter=['codePostal = "63000"'],
    sort=["nom:asc"],
    limit=10,
)

for club in result.hits or []:
    print(club.nom, club.id)
```

### Recherche par géolocalisation

```python
clubs = client.search_organismes_by_geo(
    lat=45.7772,
    lng=3.0870,
    radius_km=20,
    limit=15,
)

for club in clubs.hits or []:
    print(club.nom, club.commune)
```

### Recherche par ville

```python
clubs = client.search_organismes_by_city(
    "Lyon",
    limit=200,
)
```

## Compétitions, poules et classements

```python
competitions = client.search_competitions("NM1", limit=5)

if competitions and competitions.hits:
    competition_id = int(competitions.hits[0].id)
    competition = client.get_competition(competition_id)
    print(competition.nom)

poule_id = 123456
poule = client.get_poule(poule_id)
classement = client.get_classement(poule_id)

if poule:
    print(poule.nom)

for equipe in classement or []:
    print(
        equipe.position,
        equipe.organisme_nom_simple or equipe.organisme_nom,
        equipe.points,
    )
```

Les identifiants de poule sont disponibles dans les résultats de recherche et les objets de compétition ou d’engagement.

## Rencontres et matchs

```python
rencontres = client.search_rencontres("ASVEL", limit=10)

for rencontre in rencontres.hits or []:
    print(
        rencontre.id,
        rencontre.date_rencontre,
        rencontre.nom_equipe1,
        rencontre.nom_equipe2,
    )
```

Pour récupérer les détails d’une rencontre, de son engagement ou de ses équipes :

```python
rencontre = client.get_rencontre("IDENTIFIANT_RENCONTRE")
engagement = client.get_engagement("IDENTIFIANT_ENGAGEMENT")
equipes = client.get_equipes(123456)
lives = client.get_lives()
```

## Salles, terrains et tournois

```python
salles = client.search_salles("Maison des Sports", limit=10)
terrains = client.search_terrains("Gymnase", limit=10)
tournois = client.search_tournois("Paris", limit=10)

for salle in salles.hits or []:
    commune = salle.commune
    print(
        salle.libelle,
        salle.adresse,
        commune.code_postal if commune else None,
        commune.libelle if commune else None,
    )
```

## Recherche globale

`multi_search()` interroge simultanément les index Meilisearch disponibles :

```python
results = client.multi_search("Lyon")

for result in results or []:
    print(type(result).__name__, len(result.hits))
```

## Utilisation asynchrone

Toutes les recherches exposent une variante `_async()`. Les méthodes REST exposent également une variante `_async()` lorsque nécessaire.

```python
import asyncio

from ffbb_data_client import FFBBDataClient


async def main():
    client = FFBBDataClient.create()

    clubs = await client.search_organismes_async("Lyon", limit=5)
    lives = await client.get_lives_async()

    if clubs:
        for club in clubs.hits or []:
            print(club.nom)

    print(f"{len(lives or [])} match(s) en direct")

    await client.aclose()


asyncio.run(main())
```

### Streaming paginé

Plusieurs collections peuvent être parcourues sans charger toute la réponse en mémoire :

```python
async for rencontre in client.aiter_all_rencontres(
    page_size=100,
    max_items=500,
):
    print(rencontre.id)
```

Générateurs disponibles :

- `aiter_all_rencontres()`
- `aiter_all_salles()`
- `aiter_all_terrains()`
- `aiter_all_tournois()`
- `aiter_all_engagements()`
- `aiter_all_formations()`
- `aiter_all_entraineurs()`
- `aiter_all_communes()`
- `aiter_all_officiels()`
- `aiter_all_pratiques()`

## API REST optionnelle

Après installation de l’extra `server`, le package peut démarrer une API FastAPI :

```bash
uvicorn ffbb_data_client.api:app --host 0.0.0.0 --port 8000
```

Documentation interactive :

- Swagger UI : `http://localhost:8000/docs`
- OpenAPI JSON : `http://localhost:8000/openapi.json`
- Healthcheck : `http://localhost:8000/health`
- Readiness : `http://localhost:8000/health/ready`
- Métriques Prometheus : `http://localhost:8000/metrics`

Principales routes :

```text
GET /api/v1/search
GET /api/v1/club/{id}
GET /api/v1/club/{id}/teams
GET /api/v1/club/{id}/matches
GET /api/v1/poule/{id}
GET /api/v1/poule/{id}/classement
GET /api/v1/lives
GET /api/v1/assets/{asset_id}
GET /api/v1/salle/{id}
GET /api/v1/competition/{id}
```

### Cache HTTP de l’API REST

L’API annonce ses durées de cache dans `Cache-Control`. La colonne CDN correspond
à `s-maxage` et s’applique si le proxy partagé respecte les en-têtes de l’API.

| Réponses | Durée de fraîcheur CDN |
| --- | --- |
| Matchs, rencontres, poules et classements | 10 min pendant les créneaux de match ; jusqu’à 6 h en dehors |
| Fiches de club et de compétition, listes d’équipes | 6 h |
| Poules ou classements indisponibles (`degraded: true`) | 5 min ; le résultat vide ne signifie pas que les données n’existent pas |
| Recherche globale (`/api/v1/search`) | 1 h ; jusqu’à 200 résultats par index, sans flux RSS |
| Ressources introuvables (`404` propres via le pipeline) | 1 h ; évite les requêtes répétées vers Meilisearch |

Les créneaux de match sont définis en **heure de Paris** : vendredi de 19 h à
minuit, samedi et dimanche de 8 h à minuit. Minuit laisse une marge de 30 min
pour la saisie des scores après 23 h 30. Hors créneau, la durée de fraîcheur
diminue à l’approche du prochain créneau, avec un minimum de 60 s. Cette
politique est la même pour tous les identifiants. `/api/v1/lives` conserve
son cache court de 30 s et ne passe pas par le cache Cloudflare de l’API hébergée.

Ce cache partagé est distinct du cache HTTP Hishel utilisé par le SDK pour
ses appels aux sources de données.

### Performances, Singleflight et Edge Cache (v2.5.2)

En complément du cache CDN HTTP, le serveur FastAPI et le relais Cloudflare Worker
combinent compression **GZip** (`minimum_size=1000`), revalidation **`ETag` / `304`**,
déduplication **singleflight** (`AsyncSingleflightCache`, `_salle_inflight`, `_asset_inflight`)
et **Edge Cache Cloudflare** par route :

| Scénario | Avant (`v2.5.1`) | Après (`v2.5.2` + Worker Edge Cache) | Gain observé / estimé |
| --- | --- | --- | --- |
| **Gros payloads JSON** (ex. `/api/v1/search`) | Non compressé (~463 Ko, ~660 ms) | `GZipMiddleware` + cache chaud (~50 Ko, ~71 ms) | **-89 %** de bande passante et latence (mesuré) |
| **Revalidation logos** (`/api/v1/assets/{uuid}`) | Téléchargement complet à chaque revalidation | `ETag` + `If-None-Match` → `304 Not Modified` | **-100 %** de payload sur revalidation |
| **Requêtes répétées** (`/salle`, `/rencontre`, `/poule`, `/competition`, `/saisons`, `/lives`) | 1 appel Directus/Meilisearch par requête (~150–400 ms) | Hit RAM serveur (< 5 ms) ou Edge Cloudflare (~15–30 ms), 0 appel `api.ffbb.com` | **-85 % à -98 %** de latence et **-80 % à -95 %** d’appels amont |
| **Pic concurrent** (N utilisateurs / matchs d’un même club) | N appels amont simultanés (ex. 50 lookups pour la même salle) | 1 seul appel amont mutualisé (`asyncio.shield`) | **-80 % à -98 %** de requêtes amont (facteur 1/N) |
| **Enrichissement `get_club_matches`** (salle + logo adversaire) | Séquentiel (salle puis logo) | Parallèle (`asyncio.gather`) + singleflight salles | **-35 % à -50 %** à froid |
| **`/api/v1/poule/{id}` en cooldown 429 Directus** | Blocage jusqu’au timeout de 6 000 ms | Fast-fail immédiat Meilisearch / archive (< 50 ms) | **-99 %** de latence en mode dégradé |
| **`/health/ready`** (Directus + Meilisearch) | Sondes séquentielles | Sondes parallèles (`asyncio.gather`) | **-30 % à -50 %** |
| **Robustesse** (sémaphore / WAF / `TokenManager`) | Risque de fuite de sémaphore sur annulation ou repli direct `api.ffbb.com` | Libération garantie, circuit WAF respecté, verrouillage proxy strict | Fiabilité accrue (zéro deadlock silencieux) |

## Configuration

Le SDK fonctionne sans fichier de configuration. Les variables suivantes permettent de surcharger certains comportements :

| Variable | Valeur par défaut | Usage |
| --- | --- | --- |
| `FFBB_ENABLE_DIRECTUS` | `0` | Active les appels Directus avec `1` (à utiliser avec le relais Cloudflare Worker ; `1` en production) |
| `MEILISEARCH_BEARER_TOKEN` | résolution automatique | Jeton Meilisearch explicite |
| `API_FFBB_APP_BEARER_TOKEN` | résolution automatique | Jeton Directus explicite |
| `API_FFBB_BASE_URL` | `https://api.ffbb.com/` | URL Directus ou relais Cloudflare Worker (`workers/ffbb-directus-proxy/`) |
| `FFBB_DIRECTUS_PROXY_SECRET` | — | Secret partagé envoyé dans `X-FFBB-Proxy-Secret` vers `API_FFBB_BASE_URL` |
| `FFBB_USER_AGENT` | `FFBB/2.4.1 (...)` | User-Agent HTTP (par défaut celui de l’application Android FFBB) |
| `HTTP_PROXY` | aucun | Proxy HTTP sortant |
| `HTTPS_PROXY` | aucun | Proxy HTTPS sortant |

Vous pouvez aussi fournir les jetons directement :

```python
client = FFBBDataClient.create(
    meilisearch_bearer_token="...",
    api_bearer_token="...",
)
```

### Relais Directus via Cloudflare Worker (anti-blocage BunnyCDN)

Si votre IP résidentielle ou serveur reçoit un `HTTP 403` BunnyCDN sur `api.ffbb.com`, vous pouvez déployer le relais lecture seule fourni dans [`workers/ffbb-directus-proxy/`](workers/ffbb-directus-proxy/README.md) (plan gratuit Cloudflare Workers) et activer Directus proprement :

```bash
export FFBB_ENABLE_DIRECTUS=1
export API_FFBB_BASE_URL="https://ffbb-directus-proxy.<votre-compte>.workers.dev/"
export FFBB_DIRECTUS_PROXY_SECRET="<votre-secret-partage>"
```

Le SDK envoie alors automatiquement l'en-tête `X-FFBB-Proxy-Secret` uniquement vers `API_FFBB_BASE_URL` (jamais vers d'autres hôtes), masque le secret dans les logs, et conserve Meilisearch en filet de repli automatique.

## Gestion des erreurs

Le package expose une hiérarchie d’exceptions dédiée :

```python
from ffbb_data_client import (
    FFBBError,
    FFBBHTTPError,
    FFBBNotFoundError,
    FFBBRateLimitError,
)

try:
    club = client.get_organisme(999999999)
except FFBBNotFoundError:
    print("Club introuvable")
except FFBBRateLimitError:
    print("Limite de requêtes atteinte")
except FFBBHTTPError as exc:
    print(exc)
except FFBBError as exc:
    print("Erreur FFBB :", exc)
```

Certaines méthodes de lecture peuvent retourner `None` lorsque la ressource est absente ou temporairement indisponible.

## Architecture

### Architecture de production (Edge, Homelab, Worker & Résilience)

```mermaid
flowchart TB
    subgraph Clients["Consommateurs"]
        SCBA["scba.desimone.fr\n(Vercel)"]
        HOOPS["hoops63.desimone.fr\n(WordPress)"]
        HA["Home Assistant\n& Clients externes"]
    end

    subgraph CF_API["Cloudflare Edge — ffbb-api.desimone.fr"]
        WAF_API["WAF Zone desimone.fr\n(dotfiles, bots, hôtes décommissionnés)"]
        EDGE_CACHE["Cache Edge Cloudflare (~76% HIT)\ns-maxage=30s..24h · SWR · stale-if-error=86400"]
    end

    subgraph LAN["Homelab LAN (Proxmox / Dokploy)"]
        ADGUARD["AdGuard Home (192.168.1.31)\nSplit-DNS *.desimone.fr\nExclusion: @@||ffbb-proxy.desimone.fr^"]
        ZORAXY["Zoraxy Reverse Proxy\n(192.168.1.119)"]

        subgraph APP["Conteneur FastAPI — ffbb-data-client (768 MiB · 2 workers Uvicorn)"]
            ROUTERS["Routers FastAPI\n/club · /poule · /competition · /rencontre\n/salle · /search · /lives · /assets (GET+HEAD)"]
            SF_CACHE["AsyncSingleflightCache\n(LRU borné + asyncio.shield)\nIsolation mode Directus/Meilisearch"]
            PIPELINE["DataSourcePipeline\n• Directus-first (FFBB_ENABLE_DIRECTUS=1)\n• Rate Limiter AIMD (429) & Fast-Fail\n• Disjoncteur WAF BunnyCDN (30s)\n• 403 Directus → 404 cachable | WAF → 503"]
            WATCHDOG["Watchdog Mémoire\npurge LRU + SQLite shrink_memory\n+ gc.collect + glibc malloc_trim(0)"]
            SQLITE[("Archive SQLite WAL\npoule_archive.db\ncache_size=-4000")]
            LOGOS[("Logos WebP locaux\n2 754+ nationaux + overrides\nETag SHA-256 · 304")]
        end
    end

    subgraph CF_WORKER["Cloudflare Edge — ffbb-proxy.desimone.fr (IP sortantes Cloudflare)"]
        WAF_PROXY["WAF Liste Blanche\nBloque tout trafic sans\nX-FFBB-Proxy-Secret (hors /health)"]
        WORKER["Worker ffbb-directus-proxy\n• Vérification secret temps constant\n• caches.default (clé sans Authorization)\n• /items/configuration exclu du cache\n• x-worker-cache-status: HIT | MISS"]
    end

    subgraph UPSTREAM["Sources Amont & Filets de Repli"]
        DIRECTUS["Directus FFBB\napi.ffbb.com (BunnyCDN WAF)\nSource prioritaire"]
        MEILI["Meilisearch FFBB\nmeilisearch-prod.ffbb.app\nRecherches & Repli dégradé"]
        FALLBACK["SportsRegions / Score'n'co\nHistorique & secours"]
        GH_REL["GitHub Release logos-national\nSync quotidienne par ETag"]
    end

    SCBA & HOOPS & HA -->|HTTPS| WAF_API --> EDGE_CACHE
    EDGE_CACHE -->|MISS / EXPIRED| ZORAXY --> ROUTERS
    ROUTERS --> SF_CACHE --> PIPELINE
    ROUTERS --> LOGOS
    PIPELINE --> SQLITE
    WATCHDOG -.->|Surveille & purge| SF_CACHE & SQLITE

    PIPELINE -->|"DNS via AdGuard (188.114.96.2)\nX-FFBB-Proxy-Secret"| WAF_PROXY --> WORKER
    ADGUARD -.->|Résolution LAN| PIPELINE
    WORKER -->|"GET /items, /assets, /json\n(timeout 12s)"| DIRECTUS

    PIPELINE -->|"Recherches & fallback\n(DEGRADED_CACHE_CONTROL)"| MEILI
    PIPELINE -.->|Secours historique| FALLBACK
    GH_REL -.->|"Sync fond 24h"| LOGOS
```

### Couches de cache, TTL et résilience

| Couche | Rôle | TTL / Comportement clé |
| --- | --- | --- |
| **Cloudflare Edge (`ffbb-api.desimone.fr`)** | Absorbe ~73–76 % du trafic avant le homelab | `s-maxage`: `30s` (`/lives`), `600s`→`21600s` (match-aware), `21600s` (équipes/compétitions), `86400s` (salles/logos), `3600s` (`404`) + **`stale-if-error=86400`** |
| **API FastAPI (`AsyncSingleflightCache`)** | Dédoublonne les rafales concurrentes (`asyncio.shield`) | Caches LRU bornés par endpoint ; **aucune mise en cache des replis dégradés** (`DEGRADED_CACHE_CONTROL`) |
| **Worker (`ffbb-proxy.desimone.fr`)** | Contourne le blocage IP résidentielle BunnyCDN | Protégé par WAF liste blanche + `X-FFBB-Proxy-Secret` ; **`caches.default`** (`60s` `/items/`, `600s` salles/saisons/compétitions, `86400s` assets, `0s` `/items/configuration`) |
| **Résilience `403` / `429` / RAM** | Zéro `500` sur archives, zéro tempête WAF, RSS maîtrisée | `403` Directus → fallback Meilisearch puis `404` cachable ; BunnyCDN WAF → disjoncteur `30s` + `503 Retry-After` ; watchdog `purge + shrink_memory + gc + malloc_trim(0)` |

### Organisation du package Python

```text
src/ffbb_data_client/
├── clients/       clients REST, Meilisearch et façades sync/async
├── models/        modèles typés, principalement des dataclasses
├── helpers/       requêtes, filtres, fallback Meilisearch
├── utils/         cache, jetons, concurrence et validation
├── data/          découvertes OpenAPI, index et dictionnaires
├── server/        application FastAPI (routers, cache, middleware)
└── api.py         point d’entrée compatible `uvicorn ffbb_data_client.api:app`
```

Principes actuels :

- Meilisearch-first pour les recherches ;
- objets typés pour les résultats publics, avec dataclasses et Pydantic ;
- interfaces synchrones et asynchrones en miroir ;
- fallback défensif lorsque l’aval upstream est indisponible ;
- cache HTTP distinct pour les sessions sync et async ;
- workflows de découverte du schéma et de smoke test production ;
- marqueur `py.typed` pour l’ergonomie avec mypy.

## Compatibilité

- Python : 3.10 à 3.14 ;
- systèmes : Linux, macOS et Windows ;
- transports : `httpx` synchrone et asynchrone ;
- validation : Pydantic v2 sur les modèles qui l’utilisent ;
- packaging : PyPI, uv et pip ;
- licence : Apache-2.0.

## Développement

```bash
git clone https://github.com/nickdesi/ffbb-data-client.git
cd ffbb-data-client

python -m venv .venv
source .venv/bin/activate

pip install -e ".[testing]"
pytest
pre-commit run --all-files
```

Voir aussi :

- [Guide de contribution](CONTRIBUTING.rst)
- [Guide de test local](LOCAL_CI_GUIDE.md)
- [Architecture](docs/architecture.rst)
- [Dictionnaire des données](docs/data_dictionary.rst)
- [Notes de release](RELEASE_NOTES.md)

## Licence

Distribué sous licence [Apache-2.0](LICENSE.txt).

<div align="center">

**Conçu pour le basketball français.**

Si cette bibliothèque vous est utile, pensez à lui attribuer une étoile sur GitHub.

</div>
