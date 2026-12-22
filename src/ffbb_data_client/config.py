"""Centralized configuration for FFBB API client."""

import os

# API URLs
API_FFBB_BASE_URL = (
    os.getenv("API_FFBB_BASE_URL", "https://api.ffbb.com/").rstrip("/") + "/"
)
MEILISEARCH_BASE_URL = "https://meilisearch-prod.ffbb.app/"

# HTTP Headers
# User-Agents officiels décompilés depuis l'application mobile React Native officielle (Hermes) v2.4.1 (Build 2412)
DEFAULT_ANDROID_USER_AGENT = (
    "FFBB/2.4.1 (Linux; U; Android 14; com.ffbb.ffbb; Build/2412)"
)
DEFAULT_ANDROID_LEGACY_USER_AGENT = "FFBB/1.6.7.42 Dalvik/2.1.0 (Linux; U; Android 5.1.1; Android SDK built for x86 Build/LMY48X)"
DEFAULT_IOS_USER_AGENT = "FFBB/2.4.1 (iPhone; iOS 18.0; Scale/3.00)"
DEFAULT_SAFARI_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"

# Use official FFBB Android mobile app User-Agent by default, overridable via FFBB_USER_AGENT.
DEFAULT_USER_AGENT = os.getenv("FFBB_USER_AGENT", DEFAULT_ANDROID_USER_AGENT)

# En-têtes réalistes Browser / Mobile Grade (anti-profilage WAF / BunnyCDN)
DEFAULT_HEADERS: dict[str, str] = {
    "user-agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://competitions.ffbb.com/",
    "Origin": "https://competitions.ffbb.com",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
}

# Liste ordonnée de repli en cas de blocage WAF BunnyCDN
FALLBACK_USER_AGENTS: list[str] = list(
    dict.fromkeys(
        [
            DEFAULT_USER_AGENT,
            DEFAULT_ANDROID_USER_AGENT,
            DEFAULT_ANDROID_LEGACY_USER_AGENT,
            DEFAULT_IOS_USER_AGENT,
            DEFAULT_SAFARI_USER_AGENT,
        ]
    )
)

# Environment variable names for tokens
ENV_API_TOKEN = "API_FFBB_APP_BEARER_TOKEN"  # noqa: S105
ENV_MEILISEARCH_TOKEN = "MEILISEARCH_BEARER_TOKEN"  # noqa: S105
ENV_ENABLE_DIRECTUS = "FFBB_ENABLE_DIRECTUS"
ENV_DIRECTUS_PROXY_SECRET = "FFBB_DIRECTUS_PROXY_SECRET"  # noqa: S105
DIRECTUS_PROXY_SECRET_HEADER = "X-FFBB-Proxy-Secret"

DIRECTUS_HOSTS: tuple[str, ...] = (
    "api.ffbb.com",
    "bo.ffbb.com",
    "bo.ffbb.app",
    "api.ffbb.app",
)


def get_directus_proxy_headers() -> dict[str, str]:
    """Return the Cloudflare Worker proxy auth header when configured."""
    secret = os.getenv(ENV_DIRECTUS_PROXY_SECRET, "").strip()
    if not secret:
        return {}
    return {DIRECTUS_PROXY_SECRET_HEADER: secret}


def is_directus_url(url: str) -> bool:
    """Return True if URL targets a FFBB Directus host or configured Directus proxy."""
    if any(h in url for h in DIRECTUS_HOSTS):
        return True
    configured_base = os.getenv("API_FFBB_BASE_URL", "").strip()
    if configured_base:
        normalized = configured_base.rstrip("/") + "/"
        if url.startswith(normalized):
            return True
    return False


def is_directus_enabled() -> bool:
    """Return True unless Directus REST calls are explicitly disabled (default: enabled)."""
    return os.getenv(ENV_ENABLE_DIRECTUS, "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def is_directus_explicitly_disabled() -> bool:
    """Return True when FFBB_ENABLE_DIRECTUS is explicitly set to a falsy value."""
    raw = os.getenv(ENV_ENABLE_DIRECTUS)
    if raw is None:
        return False
    return raw.strip().lower() in ("0", "false", "no", "off")


# Jetons par défaut résilients en cas de verrouillage BunnyCDN WAF sur /items/configuration
DEFAULT_FALLBACK_API_TOKEN = "bvBdsqADOnQmvFNzDRQnzYYw2g2J1ad6"  # noqa: S105
DEFAULT_FALLBACK_MEILISEARCH_TOKEN = (  # noqa: S105
    "98f07e4d3869853c218a0f65edce2ae56cc670728d9bcb8b035a5107ce1b55dc"
)

# API Endpoint Paths (relative to base URL)
ENDPOINT_CONFIGURATION = "items/configuration"
ENDPOINT_LIVES = "json/lives.json"
ENDPOINT_COMPETITIONS = "items/ffbbserver_competitions"
ENDPOINT_POULES = "items/ffbbserver_poules"
ENDPOINT_SAISONS = "items/ffbbserver_saisons"
ENDPOINT_ORGANISMES = "items/ffbbserver_organismes"
ENDPOINT_RENCONTRES = "items/ffbbserver_rencontres"
ENDPOINT_ENGAGEMENTS = "items/ffbbserver_engagements"
ENDPOINT_FORMATIONS = "items/ffbbserver_formations"
ENDPOINT_ENTRAINEURS = "items/ffbbserver_entraineurs"
ENDPOINT_COMMUNES = "items/ffbbserver_communes"
ENDPOINT_OFFICIELS = "items/ffbbserver_officiels"
ENDPOINT_SALLES = "items/ffbbserver_salles"
ENDPOINT_TERRAINS = "items/ffbbserver_terrains"
ENDPOINT_TOURNOIS = "items/ffbbserver_tournois"
ENDPOINT_PRATIQUES = "items/ffbbnational_pratiques"
ENDPOINT_SESSIONS = "items/ffbbserver_sessions"
ENDPOINT_GENIUS_SPORT_MATCHES = "items/genius_sport_matches"
ENDPOINT_GENIUS_SPORTS_LIVE_LOGS = "items/genius_sports_live_logs"
ENDPOINT_REMATCH_VIDEOS = "items/rematch_videos"
ENDPOINT_EDF_ARENAS = "items/edf_arenas"
ENDPOINT_EDF_CAMPAIGNS = "items/edf_campaigns"
ENDPOINT_EDF_CITIES = "items/edf_cities"
ENDPOINT_EDF_COACHES = "items/edf_coaches"
ENDPOINT_EDF_COMPETITION_TYPES = "items/edf_competition_types"
ENDPOINT_EDF_COUNTRIES = "items/edf_countries"
ENDPOINT_EDF_MATCHES = "items/edf_matches"
ENDPOINT_EDF_OPPONENTS = "items/edf_opponents"
ENDPOINT_EDF_PLAYERS = "items/edf_players"
ENDPOINT_EDF_POSITIONS = "items/edf_positions"
ENDPOINT_EDF_ROSTERS = "items/edf_rosters"
ENDPOINT_EDF_SELECTION = "items/edf_selection"
ENDPOINT_EDF_STAFFS = "items/edf_staffs"
ENDPOINT_EDF_TEAMS = "items/edf_teams"
ENDPOINT_ASSETS = "assets/"
ENDPOINT_OPENAPI = "server/specs/oas"

# Meilisearch Endpoint Paths
MEILISEARCH_ENDPOINT_MULTI_SEARCH = "multi-search"

# Meilisearch Index UIDs
MEILISEARCH_INDEX_ORGANISMES = "ffbbserver_organismes"
MEILISEARCH_INDEX_RENCONTRES = "ffbbserver_rencontres"
MEILISEARCH_INDEX_TERRAINS = "ffbbserver_terrains"
MEILISEARCH_INDEX_SALLES = "ffbbserver_salles"
MEILISEARCH_INDEX_TOURNOIS = "ffbbserver_tournois"
MEILISEARCH_INDEX_COMPETITIONS = "ffbbserver_competitions"
MEILISEARCH_INDEX_ENGAGEMENTS = "ffbbserver_engagements"
MEILISEARCH_INDEX_FORMATIONS = "ffbbserver_formations"
MEILISEARCH_INDEX_PRATIQUES = "ffbbnational_pratiques"
MEILISEARCH_INDEX_NEWS = "ffbbsite_news"
MEILISEARCH_INDEX_YOUTUBE_VIDEOS = "youtube_videos"
MEILISEARCH_INDEX_RSS = "ffbbnational_rss"
MEILISEARCH_INDEX_GALERIES = "ffbbnational_galeries"

MEILISEARCH_INDEX_UIDS = [
    MEILISEARCH_INDEX_ORGANISMES,
    MEILISEARCH_INDEX_RENCONTRES,
    MEILISEARCH_INDEX_TERRAINS,
    MEILISEARCH_INDEX_SALLES,
    MEILISEARCH_INDEX_TOURNOIS,
    MEILISEARCH_INDEX_COMPETITIONS,
    MEILISEARCH_INDEX_ENGAGEMENTS,
    MEILISEARCH_INDEX_FORMATIONS,
    MEILISEARCH_INDEX_PRATIQUES,
    MEILISEARCH_INDEX_NEWS,
    MEILISEARCH_INDEX_YOUTUBE_VIDEOS,
    MEILISEARCH_INDEX_RSS,
    MEILISEARCH_INDEX_GALERIES,
]

# Meilisearch Default Facets per Index
MEILISEARCH_FACETS_ORGANISMES = [
    "type_association.libelle",
    "type",
    "labellisation",
    "offresPratiques",
]
MEILISEARCH_FACETS_RENCONTRES = [
    "competitionId.categorie.code",
    "competitionId.typeCompetition",
    "niveau",
    "competitionId.sexe",
    "organisateur.nom",
    "organisateur.id",
    "competitionId.nomExtended",
]
MEILISEARCH_FACETS_TOURNOIS = [
    "sexe",
    "tournoiTypes3x3.libelle",
    "tournoiType",
]
MEILISEARCH_FACETS_PRATIQUES = [
    "label",
    "type",
]
MEILISEARCH_FACETS_ENGAGEMENTS = [
    "clubPro",
    "idCompetition.categorie.code",
    "idCompetition.categorie.libelle",
    "idCompetition.code",
    "idCompetition.nom",
    "idCompetition.sexe",
    "idPoule.nom",
    "niveau.code",
    "niveau.libelle",
]
MEILISEARCH_FACETS_FORMATIONS = [
    "date_end_formatted",
    "date_start_formatted",
    "domain",
    "mode",
    "place",
    "places",
    "postal_code",
    "postal_codes",
    "theme",
    "type",
]
MEILISEARCH_FACETS_NEWS = [
    "category",
    "categories",
    "type",
]
MEILISEARCH_FACETS_YOUTUBE_VIDEOS = [
    "tags",
    "type",
]
MEILISEARCH_FACETS_RSS = [
    "categories",
    "tags",
]
MEILISEARCH_FACETS_GALERIES = [
    "tags",
    "type",
]
