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

[Documentation](docs/) · [Exemples](examples/) · [Changelog](CHANGELOG.md)

</div>

---

> [!IMPORTANT]
> **Fin de l'API publique ouverte — Accès privé par clé API (`X-API-Key`)**
> L'instance hébergée précédemment accessible publiquement est désormais **privée** : toute requête externe sans clé API valide (`X-API-Key` ou `Authorization: Bearer`) reçoit `HTTP 401/403`.
> Pour utiliser les données FFBB en toute autonomie, utilisez directement le **SDK Python** (`pip install ffbb-data-client`) ou **auto-hébergez votre propre instance FastAPI** (`pip install "ffbb-data-client[server]"`) ainsi que votre propre passerelle Edge (voir [Configuration](#configuration)).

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

Depuis la version `2.5.5`, le SDK interroge **Directus en priorité par défaut (`FFBB_ENABLE_DIRECTUS=1`)** pour garantir la fraîcheur temps réel des scores et engagements (identique à `competitions.ffbb.com`), avec repli automatique sur Meilisearch en cas d'indisponibilité ou de limitation de débit. Il reste possible de forcer le mode Meilisearch seul via `FFBB_ENABLE_DIRECTUS=0`.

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

> **Auto-hébergement uniquement** : ce projet ne fournit **aucune instance publique partagée**. Chaque utilisateur ou organisation doit utiliser le SDK directement ou héberger sa propre instance FastAPI (et, si besoin, sa propre passerelle Edge).

Après installation de l’extra `server`, le package peut démarrer une API FastAPI :

```bash
uvicorn ffbb_data_client.api:app --host 0.0.0.0 --port 8000
```

Ou directement via l’image Docker multi-architecture (`linux/amd64`, `linux/arm64`) publiée sur **GitHub Container Registry (GHCR)** :

```bash
docker run -d \
  --name ffbb-api \
  -p 8000:8000 \
  -e FFBB_ENABLE_DIRECTUS=1 \
  ghcr.io/nickdesi/ffbb-data-client:latest
```

*(Optionnel : ajoutez `-e FFBB_API_KEY=<votre-cle>` pour privatiser votre instance, et `-e API_FFBB_BASE_URL=... -e FFBB_DIRECTUS_PROXY_SECRET=...` si vous utilisez une passerelle Edge.)*

Documentation interactive :

- Swagger UI : `http://localhost:8000/docs`
- OpenAPI JSON : `http://localhost:8000/openapi.json`
- Healthcheck (liveness Docker, sans appel amont) : `http://localhost:8000/health`
- Readiness (supervision Directus + Meilisearch) : `http://localhost:8000/health/ready`
- Métriques Prometheus : `http://localhost:8000/metrics`

*(Par défaut, l’image Docker lance 2 workers `uvicorn` avec un budget Directus réparti par processus : `FFBB_MAX_RPS=1.5`, `FFBB_MAX_BURST=1`, `FFBB_MAX_CONCURRENCY=1`, soit 3 req/s et 2 requêtes simultanées par conteneur. Le limiteur étant local à chaque processus, adaptez ces variables si vous déployez plusieurs réplicas.)*

Principales routes :

```text
GET /api/v1/search
GET /api/v1/club/{id}
GET /api/v1/club/{id}/teams
GET /api/v1/club/{id}/matches
GET /api/v1/club/{id_or_code}/logo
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

### Performances, Singleflight et Edge Cache (v2.5.2+)

En complément du cache CDN HTTP, le serveur FastAPI et sa couche de cache Edge
combinent compression **GZip** (`minimum_size=1000`), revalidation **`ETag` / `304`**,
déduplication **singleflight** (`AsyncSingleflightCache`, `_salle_inflight`, `_asset_inflight`)
et **cache Edge** par route :

| Scénario | Avant (`v2.5.1`) | Après (`v2.5.2+` + Edge Cache) | Gain observé / estimé |
| --- | --- | --- | --- |
| **Gros payloads JSON** (ex. `/api/v1/search`) | Non compressé (~463 Ko, ~660 ms) | `GZipMiddleware` + cache chaud (~50 Ko, ~71 ms) | **-89 %** de bande passante et latence (mesuré) |
| **Revalidation logos** (`/api/v1/assets/{uuid}`, `/api/v1/club/{id_or_code}/logo`) | Téléchargement complet à chaque revalidation | `ETag` + `If-None-Match` → `304 Not Modified` (index O(1) 2 789+ clubs) | **-100 %** de payload sur revalidation |
| **Requêtes répétées** (`/salle`, `/rencontre`, `/poule`, `/competition`, `/saisons`, `/lives`) | 1 appel amont par requête (~150–400 ms) | Hit RAM serveur (< 5 ms) ou Edge (~15–30 ms), 0 appel amont | **-85 % à -98 %** de latence et **-80 % à -95 %** d’appels amont |
| **Pic concurrent** (N utilisateurs / matchs d’un même club) | N appels amont simultanés (ex. 50 lookups pour la même salle) | 1 seul appel amont mutualisé (`asyncio.shield`) | **-80 % à -98 %** de requêtes amont (facteur 1/N) |
| **Enrichissement `get_club_matches`** (salle + logo adversaire) | Séquentiel (salle puis logo) | Parallèle (`asyncio.gather`) + singleflight salles | **-35 % à -50 %** à froid |
| **`/api/v1/poule/{id}` sous limitation de débit (`429`)** | Blocage jusqu’au timeout de 6 000 ms | Fast-fail immédiat Meilisearch / archive (< 50 ms) | **-99 %** de latence en mode dégradé |
| **`/health/ready`** (Directus + Meilisearch) | Sondes séquentielles | Sondes parallèles (`asyncio.gather`) | **-30 % à -50 %** |
| **Robustesse** (sémaphore / disjoncteur / `TokenManager`) | Risque de fuite de sémaphore sur annulation | Libération garantie, disjoncteur respecté, gestion propre des jetons | Fiabilité accrue (zéro deadlock silencieux) |

## Configuration

Le SDK fonctionne sans fichier de configuration. Les variables suivantes permettent de surcharger certains comportements :

| Variable | Valeur par défaut | Usage |
| --- | --- | --- |
| `FFBB_ENABLE_DIRECTUS` | `1` | Active Directus en priorité par défaut (`0` pour forcer le mode Meilisearch uniquement) |
| `MEILISEARCH_BEARER_TOKEN` | résolution automatique | Jeton Meilisearch explicite |
| `API_FFBB_APP_BEARER_TOKEN` | résolution automatique | Jeton Directus explicite |
| `API_FFBB_BASE_URL` | `https://api.ffbb.com/` | URL de base Directus (ou passerelle HTTP lecture seule personnalisée) |
| `FFBB_DIRECTUS_PROXY_SECRET` | — | Secret partagé optionnel envoyé vers une passerelle HTTP personnalisée |
| `FFBB_API_KEY` | — | Optionnel : active l'authentification par clé API (`X-API-Key` ou `Bearer`) sur `/api/*` pour privatiser une instance FastAPI |
| `FFBB_API_KEY_TRUSTED_ORIGINS` | — | Optionnel : origines autorisées (`Origin`/`Referer`, séparées par des virgules) lorsque `FFBB_API_KEY` est active |
| `FFBB_USER_AGENT` | défaut SDK | User-Agent HTTP personnalisable |
| `HTTP_PROXY` | aucun | Proxy HTTP sortant |
| `HTTPS_PROXY` | aucun | Proxy HTTPS sortant |

Vous pouvez aussi fournir les jetons directement :

```python
client = FFBBDataClient.create(
    meilisearch_bearer_token="...",
    api_bearer_token="...",
)
```

### Quel mode choisir selon votre environnement ?

| Environnement | Configuration recommandée | Comportement |
| --- | --- | --- |
| **Poste local / serveur standard** | Défaut (`FFBB_ENABLE_DIRECTUS=1`) | Données officielles Directus temps réel + repli automatique Meilisearch |
| **CI / GitHub Actions / Cloud (sans passerelle)** | `FFBB_ENABLE_DIRECTUS=0` | Zéro log d'erreur amont (dépend du délai de réindexation Meilisearch FFBB) |
| **Production / CI autonome temps réel** | `FFBB_ENABLE_DIRECTUS=1` + `API_FFBB_BASE_URL` + `FFBB_DIRECTUS_PROXY_SECRET` (votre propre passerelle Edge lecture seule) | Scores temps réel, cache Edge mutualisé et autonomie complète sans dépendre d'un tiers |

### Passerelle HTTP & Cache Edge (optionnel)

Pour les déploiements à fort trafic souhaitant mutualiser les appels amont derrière un cache Edge lecture seule, le client supporte une URL de passerelle dédiée :

```bash
export FFBB_ENABLE_DIRECTUS=1
export API_FFBB_BASE_URL="https://<votre-passerelle-edge>/"
export FFBB_DIRECTUS_PROXY_SECRET="<votre-secret-partage>"
```

Le secret éventuel est envoyé uniquement vers `API_FFBB_BASE_URL` et masqué dans les journaux, tout en conservant Meilisearch comme filet de repli automatique.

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

### Architecture de déploiement (Cache Edge, API FastAPI & Résilience)

```mermaid
flowchart TB
    subgraph Clients["Consommateurs"]
        WEB["Applications Web\n& Sites Clubs"]
        SDK["SDK Python\n& Clients HTTP"]
        AUTO["Intégrations\n& Automatisations"]
    end

    subgraph CF_API["CDN Edge (instance hébergée privée)"]
        EDGE_CACHE["Cache Edge\ns-maxage=30s..24h · SWR · stale-if-error=86400"]
    end

    subgraph HOST["Serveur Applicatif"]
        PROXY["Reverse Proxy HTTPS"]

        subgraph APP["Conteneur FastAPI — ffbb-data-client (multi-workers Uvicorn)"]
            ROUTERS["Routers FastAPI\n/club · /poule · /competition · /rencontre\n/salle · /search · /lives · /assets (GET+HEAD)"]
            SF_CACHE["AsyncSingleflightCache\n(LRU borné + asyncio.shield)\nIsolation des sources"]
            PIPELINE["DataSourcePipeline\n• Directus-first (FFBB_ENABLE_DIRECTUS=1)\n• Rate Limiter AIMD (429) & Fast-Fail\n• Disjoncteur amont (30s)\n• Archives 403 → 404 cachable | Indispo → 503"]
            WATCHDOG["Watchdog Mémoire\npurge LRU + SQLite shrink_memory\n+ gc.collect + glibc malloc_trim(0)"]
            SQLITE[("Archive SQLite WAL\npoule_archive.db\ncache_size=-4000")]
            LOGOS[("Cache Logos WebP\nETag SHA-256 · 304")]
        end
    end

    subgraph EDGE_GW["Passerelle Edge Lecture Seule (optionnelle)"]
        GW["Passerelle HTTP + Cache Edge\n• Authentification par secret partagé\n• Normalisation des query params\n• Mutualisation des requêtes amont"]
    end

    subgraph UPSTREAM["Sources de Données & Repli"]
        DIRECTUS["API REST FFBB\nSource prioritaire"]
        MEILI["Index Meilisearch FFBB\nRecherches & Repli dégradé"]
        FALLBACK["Sources communautaires\nHistorique & secours"]
    end

    WEB & SDK & AUTO -->|HTTPS| EDGE_CACHE
    EDGE_CACHE -->|MISS / EXPIRED| PROXY --> ROUTERS
    ROUTERS --> SF_CACHE --> PIPELINE
    ROUTERS --> LOGOS
    PIPELINE --> SQLITE
    WATCHDOG -.->|Surveille & purge| SF_CACHE & SQLITE

    PIPELINE -->|HTTPS| GW -->|"GET lecture seule\n(timeout 12s)"| DIRECTUS

    PIPELINE -->|"Recherches & fallback\n(DEGRADED_CACHE_CONTROL)"| MEILI
    PIPELINE -.->|Secours historique| FALLBACK
```

### Couches de cache, TTL et résilience

| Couche | Rôle | TTL / Comportement clé |
| --- | --- | --- |
| **CDN Edge (instance hébergée privée)** | Absorbe la majorité du trafic en lecture avant l'origine | `s-maxage`: `30s` (`/lives`), `600s`→`21600s` (match-aware), `21600s` (équipes/compétitions), `86400s` (salles/logos), `3600s` (`404`) + **`stale-if-error=86400`** |
| **API FastAPI (`AsyncSingleflightCache`)** | Dédoublonne les rafales concurrentes (`asyncio.shield`) | Caches LRU bornés par endpoint ; **aucune mise en cache des replis dégradés** (`DEGRADED_CACHE_CONTROL`) |
| **Passerelle Edge (optionnelle)** | Mutualise et met en cache les appels REST amont | Lecture seule authentifiée, query params normalisés (`60s` configuration, `180s` items, `600s` référentiels, `86400s` assets) |
| **Résilience `403` / `429` / RAM** | Zéro `500` sur archives, respect des quotas, RSS maîtrisée | `403` archives → fallback Meilisearch puis `404` cachable ; indisponibilité amont → disjoncteur `30s` + `503 Retry-After` ; watchdog `purge + shrink_memory + gc + malloc_trim(0)` |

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

- Directus-first en mode serveur (avec cache Edge multi-niveaux) pour les entités officielles fraîches, et Meilisearch pour la recherche plein texte et le repli automatique ;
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
