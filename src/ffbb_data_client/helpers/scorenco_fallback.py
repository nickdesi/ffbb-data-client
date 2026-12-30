"""Fallback et enrichissement générique via l'API GraphQL publique Score'n'co.

Score'n'co (partenaire officiel FFBB) expose un endpoint GraphQL public non bloqué
contenant l'ensemble des poules et calendriers FFBB avec leurs URLs exactes
(``competitions.ffbb.com/...&poule=<id>``), horaires confirmés au-delà de la fenêtre
glissante Meilisearch (~J+7) et lieux complets.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Generic, TypeVar
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_GRAPHQL_URL = "https://graphql.scorenco.com/v1/graphql"
_PARIS_TZ = ZoneInfo("Europe/Paris")
_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0",
    "Origin": "https://scorenco.com",
    "Referer": "https://scorenco.com/",
}
_POULE_URL_RE = re.compile(r"[?&]poule=(\d+)")
_CLUB_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_TRAILING_NUM_RE = re.compile(r"(?:^|\s|-)0*(\d{1,2})$")
_AGE_TOKEN_RE = re.compile(r"^U\d{1,2}$")
# Mots trop génériques pour identifier une équipe (les comparer créerait des faux positifs)
_STOP_TOKENS = frozenset(
    {
        "AMICALE",
        "ASSOCIATION",
        "BASKET",
        "BASKETBALL",
        "CLUB",
        "CTC",
        "DE",
        "DES",
        "DU",
        "ENT",
        "ENTENTE",
        "EQUIPE",
        "ET",
        "FEMININ",
        "FEMININE",
        "FEMININES",
        "MASCULIN",
        "MASCULINE",
        "MASCULINS",
        "MASCULINES",
        "SENIOR",
        "SENIORS",
        "VETERAN",
        "VETERANS",
        "IE",
        "JEUNESSE",
        "LA",
        "LE",
        "LES",
        "SECTION",
        "SPORT",
        "SPORTS",
        "SPORTIF",
        "SPORTIVE",
        "TEAM",
        "UNION",
    }
)

_POULE_TTL_S = 900.0
_POULE_STALE_RETRY_S = 300.0
_CLUB_ID_TTL_S = 86400.0
_CLUB_ID_NEG_TTL_S = 1800.0
_CLUB_EVENTS_TTL_S = 900.0
_COOLDOWN_S = 300.0
_MAX_CONCURRENCY = 4

_K = TypeVar("_K")
_V = TypeVar("_V")


class _BoundedLRUCache(Generic[_K, _V]):
    """Cache LRU thread-safe borné pour éviter toute croissance mémoire illimitée."""

    def __init__(self, maxsize: int = 512) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[_K, _V] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: _K, default: _V | None = None) -> _V | None:
        with self._lock:
            if key not in self._data:
                return default
            self._data.move_to_end(key)
            return self._data[key]

    def __getitem__(self, key: _K) -> _V:
        with self._lock:
            self._data.move_to_end(key)
            return self._data[key]

    def __setitem__(self, key: _K, value: _V) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._data

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


# pid -> (cached_at_monotonic, rencontres, ttl_seconds)
_POULE_CACHE: _BoundedLRUCache[str, tuple[float, list[dict[str, Any]], float]] = (
    _BoundedLRUCache(maxsize=512)
)
_POULE_INFLIGHT: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
# pid -> (nom FFBB de la compétition, nom FFBB de la poule)
_POULE_NAMES_CACHE: _BoundedLRUCache[str, tuple[str, str]] = _BoundedLRUCache(
    maxsize=512
)
# (norm_club_name, dept) -> (cached_at_monotonic, club_id | None, ttl_seconds)
_CLUB_ID_CACHE: _BoundedLRUCache[tuple[str, str], tuple[float, int | None, float]] = (
    _BoundedLRUCache(maxsize=1024)
)
# (sc_club_id, ds, de) -> (cached_at_monotonic, events, ttl_seconds)
_CLUB_EVENTS_CACHE: _BoundedLRUCache[
    tuple[int, str, str], tuple[float, list[dict[str, Any]], float]
] = _BoundedLRUCache(maxsize=512)
_CLUB_EVENTS_INFLIGHT: dict[
    tuple[int, str, str], asyncio.Task[list[dict[str, Any]]]
] = {}
# Poules (id) et clubs (nom, département) dont le dernier appel Score'n'co a échoué :
# leurs rencontres peuvent manquer ou dater d'avant la panne.
_INCOMPLETE: _BoundedLRUCache[str | tuple[str, str], bool] = _BoundedLRUCache(
    maxsize=1024
)

_CIRCUIT_STATE: dict[str, Any] = {
    "unavailable_until": 0.0,
    "half_open_probe": False,
}
_CLIENT: httpx.AsyncClient | None = None
_SEM: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None

_QUERY_POULE = """
query FfbbPouleByUrl($pat: String!) {
  competitions_competition(where: {fede_url: {_like: $pat}}, limit: 2) {
    id
    name
    fede_url
    pool
    phase
    rounds(order_by: {rank: asc}) {
      id
      rank
      name
      events(order_by: {date: asc, time: asc}) {
        id
        date
        time
        status
        place { id name address postal_code city { name } }
        playing_teams {
          role
          score
          team_in_season {
            short_name
            team { id name club { id name department { code } } }
          }
        }
      }
    }
  }
}
"""

_QUERY_FIND_CLUB = """
query FfbbFindClub($name: String!) {
  clubs_club(
    where: {name: {_ilike: $name}, sport: {slug: {_eq: "basket"}}},
    limit: 10
  ) {
    id
    name
    slug
    department { code name }
  }
}
"""

_QUERY_CLUB_EVENTS = """
query FfbbClubEvents($clubId: Int!, $ds: timestamptz!, $de: timestamptz!, $limit: Int!, $offset: Int!) {
  competitions_event_detail_by_club_id_between_dates(
    args: { id: $clubId, date_start: $ds, date_end: $de },
    order_by: [{ date: asc }, { time: asc }, { id: asc }],
    limit: $limit,
    offset: $offset
  ) {
    id
    date
    time
    status
    competition_id
    level_name
    age_category
    gender
    round { rank name }
    teams
    place { id name address postal_code city { name } }
    competition { id name fede_url pool phase }
  }
}
"""


def _is_enabled() -> bool:
    return os.getenv("FFBB_ENABLE_SCORENCO", "1").lower() not in ("0", "false", "no")


def _collapse_initials(text: str) -> str:
    """Recolle les initiales séparées d'un sigle : ``C.S.S.G.`` → ``CSSG``, ``J.A.V`` → ``JAV``."""
    out: list[str] = []
    run: list[str] = []
    for tok in text.split():
        if len(tok) == 1 and tok.isalpha():
            run.append(tok)
            continue
        if run:
            out.append("".join(run))
            run = []
        out.append(tok)
    if run:
        out.append("".join(run))
    return " ".join(out)


def _norm_label(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", str(text or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    normalized = _CLUB_NON_ALNUM_RE.sub(" ", ascii_text.upper()).strip()
    return _collapse_initials(normalized)


def teams_match(a: str, b: str) -> bool:
    """Compare deux noms d'équipes FFBB/Score'n'co en tolérant ponctuation et troncature."""
    raw_a = " ".join(str(a or "").upper().split())
    raw_b = " ".join(str(b or "").upper().split())
    if raw_a and raw_a == raw_b:
        return True
    ta = _norm_label(a).split()
    tb = _norm_label(b).split()
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    short, long = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(short) < 2:
        return False
    if long[: len(short)] == short:
        return True
    last_idx = len(short) - 1
    if long[:last_idx] != short[:last_idx]:
        return False
    return long[last_idx].startswith(short[last_idx]) or (
        len(short) == len(long) and short[last_idx].startswith(long[last_idx])
    )


def _significant_tokens(name: str) -> set[str]:
    """Tokens réellement discriminants d'un libellé d'équipe (hors mots génériques et chiffres)."""
    return {
        tok
        for tok in _norm_label(name).split()
        if len(tok) >= 3
        and tok not in _STOP_TOKENS
        and not tok.isdigit()
        and not _AGE_TOKEN_RE.match(tok)
    }


def _numeric_suffix(name: str) -> str:
    m = _TRAILING_NUM_RE.search(" ".join(str(name or "").upper().split()))
    return str(int(m.group(1))) if m else ""


def _base_without_suffix(name: str) -> str:
    return _TRAILING_NUM_RE.sub("", _norm_label(name)).strip()


def _common_prefix_len(a: str, b: str) -> int:
    return next(
        (i for i, (ca, cb) in enumerate(zip(a, b)) if ca != cb), min(len(a), len(b))
    )


def _token_prefix_hit(a: str, b: str) -> bool:
    """Rapproche deux libellés par racine commune (ORCHIES ↔ ORCHESIEN, CLERMONT ↔ CLERMONTOIS).

    Le préfixe commun doit être long (≥ 6) et couvrir l'essentiel du token le plus court,
    pour éviter de rapprocher deux villes différentes qui commencent pareil.
    """
    for ta in _significant_tokens(a):
        for tb in _significant_tokens(b):
            if len(ta) < 6 or len(tb) < 6:
                continue
            common = _common_prefix_len(ta, tb)
            if common >= 6 and common >= 0.7 * min(len(ta), len(tb)):
                return True
            # Variantes non préfixales : ORCHIES ↔ ORCHESIEN (I/E inversés).
            if SequenceMatcher(None, ta, tb).ratio() >= 0.72:
                return True
    return False


def _token_stem_hit(a: str, b: str) -> bool:
    """Vrai si un token significatif est le préfixe de l'autre (CLERMONTOIS ⊂ CLERMONTOISE).

    Contrairement à `_token_prefix_hit` (résolution club), pas de similarité floue :
    ``EGUISHEIM`` et ``RUELISHEIM`` partagent un suffixe mais ne sont pas le même club.
    """
    for ta in _significant_tokens(a):
        for tb in _significant_tokens(b):
            short, long = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
            if len(short) >= 6 and long.startswith(short):
                return True
    return False


def teams_numeric_conflict(a: str, b: str) -> bool:
    """Vrai si les deux libellés ne diffèrent que par leur numéro d'équipe (``- 2`` / ``- 3``)."""
    suf_a = _numeric_suffix(a)
    suf_b = _numeric_suffix(b)
    return bool(
        suf_a
        and suf_b
        and suf_a != suf_b
        and _base_without_suffix(a) == _base_without_suffix(b)
    )


def teams_match_loose(a: str, b: str) -> bool:
    """Compare deux libellés d'équipe FFBB ↔ Score'n'co en tolérant les noms d'engagement.

    La FFBB nomme parfois une équipe par son engagement (``IE - CTC NORD PUY DE DOME -
    MOZAC VOLVIC BASKET``, ``JEANNE D'ARC DE VICHY - 2``) là où Score'n'co utilise le nom
    court (``Mozac Volvic Basket U18``, ``JAV Vichy 3``). Un token significatif commun suffit,
    sauf si les deux libellés ne diffèrent que par leur numéro d'équipe (``- 2`` / ``- 3``).
    """
    if teams_match(a, b):
        return True
    if teams_numeric_conflict(a, b):
        return False
    return bool(_significant_tokens(a) & _significant_tokens(b))


def scorenco_season_bounds(now: datetime | None = None) -> datetime:
    """Début de la saison FFBB en cours (1er septembre) pour interroger tout le calendrier."""
    ref = now or datetime.now(_PARIS_TZ)
    year = ref.year if ref.month >= 8 else ref.year - 1
    return datetime(year, 9, 1, tzinfo=_PARIS_TZ)


def scorenco_season_end(now: datetime | None = None) -> datetime:
    """Fin de la saison FFBB en cours (30 juin suivant)."""
    start = scorenco_season_bounds(now)
    return start.replace(year=start.year + 1, month=6, day=30)


def scorenco_club_window(now: datetime | None = None) -> tuple[str, str]:
    """Fenêtre par défaut du calendrier club : 14 derniers jours → fin de saison.

    On garde les rencontres passées récentes (comme avant) tout en publiant les horaires
    confirmés jusqu'à la fin de la saison, sans attendre la fenêtre glissante Meilisearch.
    """
    ref = now or datetime.now(_PARIS_TZ)
    ds = (ref - timedelta(days=14)).strftime("%Y-%m-%dT00:00:00Z")
    de = scorenco_season_end(ref).strftime("%Y-%m-%dT23:59:59Z")
    return ds, de


def _get_semaphore() -> asyncio.Semaphore:
    global _SEM
    loop = asyncio.get_running_loop()
    if _SEM is None or _SEM[0] is not loop:
        _SEM = (loop, asyncio.Semaphore(_MAX_CONCURRENCY))
    return _SEM[1]


def _get_client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        timeout_s = float(os.getenv("FFBB_SCORENCO_TIMEOUT_S", "5.0"))
        _CLIENT = httpx.AsyncClient(
            timeout=timeout_s,
            headers=_HEADERS,
            follow_redirects=True,
        )
    return _CLIENT


async def aclose() -> None:
    """Ferme proprement le client HTTPX partagé Score'n'co."""
    global _CLIENT
    if _CLIENT is not None and not _CLIENT.is_closed:
        await _CLIENT.aclose()
    _CLIENT = None


def clear_scorenco_cache() -> None:
    """Vide les caches mémoire et réinitialise le circuit breaker (utile pour les tests)."""
    _POULE_CACHE.clear()
    _POULE_INFLIGHT.clear()
    _POULE_NAMES_CACHE.clear()
    _CLUB_ID_CACHE.clear()
    _CLUB_EVENTS_CACHE.clear()
    _CLUB_EVENTS_INFLIGHT.clear()
    _INCOMPLETE.clear()
    _CIRCUIT_STATE["unavailable_until"] = 0.0
    _CIRCUIT_STATE["half_open_probe"] = False


async def _post_graphql(query: str, variables: dict[str, Any]) -> dict[str, Any] | None:
    """Exécute une requête GraphQL Score'n'co protégée par sémaphore et circuit breaker."""
    if not _is_enabled():
        return None
    sem = _get_semaphore()
    async with sem:
        now = time.monotonic()
        unavailable_until = float(_CIRCUIT_STATE["unavailable_until"])
        if now < unavailable_until:
            return None
        is_half_open = unavailable_until > 0.0
        if is_half_open:
            if _CIRCUIT_STATE["half_open_probe"]:
                return None
            _CIRCUIT_STATE["half_open_probe"] = True

        url = os.getenv("FFBB_SCORENCO_GRAPHQL_URL", _DEFAULT_GRAPHQL_URL)
        try:
            resp = await _get_client().post(
                url,
                json={"query": query, "variables": variables},
            )
            if resp.status_code != 200:
                logger.warning("Score'n'co HTTP %s", resp.status_code)
                _CIRCUIT_STATE["unavailable_until"] = time.monotonic() + _COOLDOWN_S
                return None
            payload = resp.json()
            if not isinstance(payload, dict) or payload.get("errors"):
                logger.debug(
                    "Score'n'co GraphQL errors: %s",
                    payload.get("errors") if isinstance(payload, dict) else payload,
                )
                return None
            _CIRCUIT_STATE["unavailable_until"] = 0.0
            return (
                payload.get("data") if isinstance(payload.get("data"), dict) else None
            )
        except Exception as exc:
            logger.debug("Score'n'co indisponible: %s", exc)
            _CIRCUIT_STATE["unavailable_until"] = time.monotonic() + _COOLDOWN_S
            return None
        finally:
            if is_half_open:
                _CIRCUIT_STATE["half_open_probe"] = False


def scorenco_time_to_paris(date_str: str, time_str: str | None) -> tuple[str, str]:
    """Convertit un timestamp UTC Score'n'co en heure locale Europe/Paris.

    Retourne ``(YYYY-MM-DDTHH:MM:00, HH:MM)``. Si ``time_str`` est absent,
    conserve minuit (``T00:00:00``, ``""``) afin de préserver « Horaire à fixer ».
    """
    d_part = str(date_str or "").strip()[:10]
    if not d_part or len(d_part) != 10:
        d_part = "1970-01-01"
    raw_t = str(time_str or "").strip()
    if raw_t:
        try:
            dt = datetime.fromisoformat(raw_t.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_PARIS_TZ)
            else:
                dt = dt.astimezone(_PARIS_TZ)
            return dt.strftime("%Y-%m-%dT%H:%M:00"), dt.strftime("%H:%M")
        except ValueError:
            pass
    return f"{d_part}T00:00:00", ""


def scorenco_place_to_salle(
    place: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str]:
    """Convertit un objet ``places_place`` Score'n'co en ``(salle_dict, location_str)``."""
    if not isinstance(place, dict):
        return None, ""
    raw_name = " ".join(str(place.get("name") or "").split())
    raw_addr = " ".join(str(place.get("address") or "").split())
    postal = str(place.get("postal_code") or "").strip()
    city_obj = place.get("city")
    city_name = (
        str(city_obj.get("name") or "").strip() if isinstance(city_obj, dict) else ""
    )
    location = raw_addr or raw_name
    if not location:
        cp_city = f"{postal} {city_name}".strip()
        location = cp_city
    elif (
        postal
        and postal not in location
        and city_name
        and city_name.lower() not in location.lower()
    ):
        location = f"{location}, {postal} {city_name}".strip(", ")

    salle_dict: dict[str, Any] = {
        "id": str(place.get("id") or ""),
        "libelle": raw_name or raw_addr,
        "adresse": raw_addr,
        "commune": {
            "codePostal": postal,
            "libelle": city_name,
        },
    }
    return (
        salle_dict if (salle_dict["libelle"] or salle_dict["adresse"]) else None
    ), location


def extract_poule_id_from_fede_url(fede_url: str | None) -> str:
    """Extrait l'identifiant numérique FFBB de poule depuis une URL ``competitions.ffbb.com``."""
    if not fede_url:
        return ""
    m = _POULE_URL_RE.search(str(fede_url))
    return m.group(1) if m else ""


def _parse_poule_competition(
    comp: dict[str, Any], pid: str, cid: str
) -> list[dict[str, Any]]:
    rencontres: list[dict[str, Any]] = []
    for rnd in comp.get("rounds") or []:
        if not isinstance(rnd, dict):
            continue
        jour = str(rnd.get("rank") or "")
        for ev in rnd.get("events") or []:
            if not isinstance(ev, dict):
                continue
            pts = ev.get("playing_teams") or []
            home = next(
                (p for p in pts if isinstance(p, dict) and p.get("role") == "home"),
                None,
            )
            away = next(
                (p for p in pts if isinstance(p, dict) and p.get("role") == "away"),
                None,
            )
            if home is None and len(pts) >= 2:
                home, away = pts[0], pts[1]
            if not isinstance(home, dict) or not isinstance(away, dict):
                continue

            def _pt_name(pt: dict[str, Any]) -> str:
                tis = pt.get("team_in_season") or {}
                team = tis.get("team") or {} if isinstance(tis, dict) else {}
                club = team.get("club") or {} if isinstance(team, dict) else {}
                return str(
                    (team.get("name") if isinstance(team, dict) else None)
                    or (club.get("name") if isinstance(club, dict) else None)
                    or ""
                ).strip()

            def _pt_team_id(pt: dict[str, Any]) -> str:
                tis = pt.get("team_in_season") or {}
                team = tis.get("team") or {} if isinstance(tis, dict) else {}
                return str(team.get("id") or "") if isinstance(team, dict) else ""

            t1 = _pt_name(home)
            t2 = _pt_name(away)
            if not t1 or not t2:
                continue

            s1_raw = home.get("score")
            s2_raw = away.get("score")
            is_played = (
                ev.get("status") == "finish"
                and s1_raw is not None
                and s2_raw is not None
                and str(s1_raw).lstrip("-").isdigit()
                and str(s2_raw).lstrip("-").isdigit()
            )
            dt_iso, horaire = scorenco_time_to_paris(
                str(ev.get("date") or ""), ev.get("time")
            )
            salle_dict, location_str = scorenco_place_to_salle(ev.get("place"))
            rencontres.append(
                {
                    "id": f"sc_{pid}_{ev.get('id')}",
                    "numero": "",
                    "numeroJournee": jour,
                    "idPoule": pid,
                    "competitionId": cid,
                    "resultatEquipe1": str(s1_raw) if is_played else "",
                    "resultatEquipe2": str(s2_raw) if is_played else "",
                    "joue": 1 if is_played else 0,
                    "nomEquipe1": t1,
                    "nomEquipe2": t2,
                    "idScorencoEquipe1": _pt_team_id(home),
                    "idScorencoEquipe2": _pt_team_id(away),
                    "logoEquipe1": "",
                    "logoEquipe2": "",
                    "date_rencontre": dt_iso,
                    "horaire": horaire,
                    "salle": salle_dict,
                    "location": location_str,
                }
            )
    return rencontres


def _club_key(club_name: str, postal_code: str) -> tuple[str, str]:
    clean_name = " ".join(str(club_name or "").split())
    return _norm_label(clean_name), str(postal_code or "").strip()[:2]


def scorenco_poule_incomplete(poule_id: int | str) -> bool:
    """Vrai si le dernier appel Score'n'co de cette poule a échoué."""
    return bool(_INCOMPLETE.get(str(poule_id).strip()))


def scorenco_club_incomplete(club_name: str, postal_code: str = "") -> bool:
    """Vrai si le dernier appel Score'n'co de ce club a échoué."""
    return bool(_INCOMPLETE.get(_club_key(club_name, postal_code)))


async def _fetch_poule_uncached(
    pid: str, cid: str, stale_fallback: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    data = await _post_graphql(_QUERY_POULE, {"pat": f"%poule={pid}%"})
    _INCOMPLETE[pid] = not data
    if not data:
        if stale_fallback:
            _POULE_CACHE[pid] = (time.monotonic(), stale_fallback, _POULE_STALE_RETRY_S)
        return stale_fallback
    comps = data.get("competitions_competition") or []
    # Préférer le match exact sur ?poule=<pid> / &poule=<pid> en fin d'URL
    chosen: dict[str, Any] | None = None
    for c in comps:
        if not isinstance(c, dict):
            continue
        if extract_poule_id_from_fede_url(c.get("fede_url")) == pid:
            chosen = c
            break
    if not chosen:
        if stale_fallback:
            _POULE_CACHE[pid] = (time.monotonic(), stale_fallback, _POULE_STALE_RETRY_S)
            return stale_fallback
        _POULE_CACHE[pid] = (time.monotonic(), [], _POULE_STALE_RETRY_S)
        return []

    _POULE_NAMES_CACHE[pid] = (
        str(chosen.get("phase") or "").strip(),
        str(chosen.get("pool") or "").strip(),
    )
    parsed = _parse_poule_competition(chosen, pid, cid)
    _POULE_CACHE[pid] = (time.monotonic(), parsed, _POULE_TTL_S)
    return parsed


def scorenco_poule_names(poule_id: int | str) -> tuple[str, str]:
    """Noms FFBB ``(compétition, poule)`` vus lors du dernier chargement de la poule.

    Score'n'co ne renseigne la compétition que pour les phases 2 et suivantes.
    """
    return _POULE_NAMES_CACHE.get(str(poule_id).strip()) or ("", "")


async def fetch_scorenco_poule_rencontres(
    poule_id: int | str, competition_id: int | str = ""
) -> list[dict[str, Any]]:
    """Récupère les rencontres d'une poule FFBB sur Score'n'co (avec horaires & salles).

    Renvoie des copies : l'appelant peut les renommer ou les compléter sans toucher au cache.
    """
    if not _is_enabled():
        return []
    pid = str(poule_id or "").strip()
    cid = str(competition_id or "").strip()
    if not pid:
        return []

    now = time.monotonic()
    cached = _POULE_CACHE.get(pid)
    if cached and (now - cached[0]) < cached[2]:
        return [dict(item) for item in cached[1]]

    stale_fallback = cached[1] if cached else []
    inflight = _POULE_INFLIGHT.get(pid)
    if inflight is None:
        inflight = asyncio.create_task(_fetch_poule_uncached(pid, cid, stale_fallback))
        _POULE_INFLIGHT[pid] = inflight
        try:
            result = await inflight
        finally:
            if _POULE_INFLIGHT.get(pid) is inflight:
                _POULE_INFLIGHT.pop(pid, None)
    else:
        result = await inflight
    return [dict(item) for item in result]


def _pick_club_candidate(
    candidates: list[dict[str, Any]], club_name: str, dept: str
) -> int | None:
    if not candidates:
        return None
    norm_target = _norm_label(club_name)

    def _dept(c: dict[str, Any]) -> str:
        d = c.get("department")
        return str(d.get("code") or "").strip() if isinstance(d, dict) else ""

    def _same_words(c: dict[str, Any]) -> bool:
        # « BEUVRAGES ASM » ↔ « ASM Beuvrages » : même mots, ordre différent.
        words = _norm_label(str(c.get("name") or "")).split()
        return bool(words) and sorted(words) == sorted(norm_target.split())

    exact = [
        c
        for c in candidates
        if _norm_label(str(c.get("name") or "")) == norm_target or _same_words(c)
    ]
    if exact:
        if dept:
            for c in exact:
                if _dept(c) == dept:
                    return int(c["id"])
        return int(exact[0]["id"])

    if dept:
        dept_hits = [c for c in candidates if _dept(c) == dept]
        if len(dept_hits) == 1:
            return int(dept_hits[0]["id"])
        if dept_hits:
            # Préférer un préfixe commun fort dans le bon département
            for c in dept_hits:
                cn = _norm_label(str(c.get("name") or ""))
                if norm_target in cn or cn in norm_target:
                    return int(c["id"])
            return int(dept_hits[0]["id"])

    if len(candidates) == 1:
        cn = _norm_label(str(candidates[0].get("name") or ""))
        if len(cn) >= 5 and (norm_target in cn or cn in norm_target):
            return int(candidates[0]["id"])
    return None


def _club_search_patterns(clean_name: str) -> list[str]:
    """Motifs progressifs : nom complet, tête d'engagement, puis token le plus discriminant."""
    patterns = [clean_name]
    head = clean_name.split(" - ", 1)[0].strip() if " - " in clean_name else clean_name
    if head and head != clean_name and len(head) >= 5:
        patterns.append(head)
    tokens = sorted(_significant_tokens(head or clean_name), key=len, reverse=True)
    if tokens and len(tokens[0]) >= 5:
        patterns.append(tokens[0])
    return list(dict.fromkeys(patterns))


async def resolve_scorenco_club_id(
    club_name: str,
    postal_code: str = "",
    sample_poule_id: str = "",
    sample_team_name: str = "",
    poule_ids: list[str] | tuple[str, ...] | None = None,
) -> int | None:
    """Résout génériquement l'ID club Score'n'co à partir du nom FFBB (+ département / poules)."""
    if not _is_enabled():
        return None
    clean_name = " ".join(str(club_name or "").split())
    if not clean_name:
        return None
    dept = str(postal_code or "").strip()[:2]
    cache_key = _club_key(club_name, postal_code)
    now = time.monotonic()
    cached = _CLUB_ID_CACHE.get(cache_key)
    can_probe_poules = bool(sample_poule_id or poule_ids)
    if (
        cached
        and (now - cached[0]) < cached[2]
        and (cached[1] is not None or not can_probe_poules)
    ):
        return cached[1]

    # 1. Recherche par motifs dégressifs (le libellé FFBB diffère souvent du nom Score'n'co)
    patterns = [clean_name, *(f"%{p}%" for p in _club_search_patterns(clean_name)[1:])]

    club_id: int | None = None
    failed = False
    for pat in patterns:
        data = await _post_graphql(_QUERY_FIND_CLUB, {"name": pat})
        if not data:
            failed = True
            continue
        candidates = [
            c
            for c in (data.get("clubs_club") or [])
            if isinstance(c, dict) and c.get("id")
        ]
        club_id = _pick_club_candidate(candidates, clean_name, dept)
        if club_id is not None:
            break

    # 2. Fallback déterministe via les poules FFBB connues du club (exact, zéro ambiguïté)
    probe_poules = [p for p in [sample_poule_id, *(poule_ids or [])] if str(p).strip()]
    target_label = sample_team_name or clean_name
    target_team = _norm_label(target_label)
    target_tokens = _significant_tokens(target_label or clean_name)
    # Un club peut avoir des dizaines d'engagements : on borne les sondes pour rester rapide.
    for probe_pid in list(dict.fromkeys(str(p).strip() for p in probe_poules))[:3]:
        if club_id is not None:
            break
        data = await _post_graphql(_QUERY_POULE, {"pat": f"%poule={probe_pid}%"})
        failed = failed or not data
        for comp in (data or {}).get("competitions_competition") or []:
            if extract_poule_id_from_fede_url(comp.get("fede_url")) != probe_pid:
                continue
            scores: dict[int, int] = {}
            for rnd in comp.get("rounds") or []:
                for ev in rnd.get("events") or []:
                    for pt in ev.get("playing_teams") or []:
                        tis = pt.get("team_in_season") or {}
                        team = tis.get("team") or {} if isinstance(tis, dict) else {}
                        club = team.get("club") or {} if isinstance(team, dict) else {}
                        cid_val = club.get("id") if isinstance(club, dict) else None
                        if not cid_val:
                            continue
                        cname = str(club.get("name") or "")
                        tname = str(team.get("name") or "")
                        if dept:
                            club_dept = str(
                                (club.get("department") or {}).get("code") or ""
                                if isinstance(club.get("department"), dict)
                                else ""
                            )
                            if club_dept and club_dept != dept:
                                continue
                        norm_cname = _norm_label(cname)
                        norm_tname = _norm_label(tname)
                        shared = len(
                            target_tokens
                            & (
                                _significant_tokens(norm_cname)
                                | _significant_tokens(norm_tname)
                            )
                        )
                        prefix_hit = _token_prefix_hit(
                            target_label or clean_name, f"{cname} {tname}"
                        )
                        if norm_cname and (
                            norm_cname == target_team
                            or norm_cname in target_team
                            or target_team in norm_cname
                        ):
                            score = 8
                        elif shared:
                            # Deux tokens discriminants (GSOS + MANS) > un seul token de ville.
                            score = 2 * shared + (1 if prefix_hit else 0)
                        elif prefix_hit:
                            score = 1
                        else:
                            continue
                        key = int(cid_val)
                        scores[key] = max(scores.get(key, 0), score)
            if not scores:
                continue
            best = max(scores.values())
            winners = [cid for cid, sc in scores.items() if sc == best]
            if len(winners) == 1:
                club_id = winners[0]

    _INCOMPLETE[cache_key] = failed and club_id is None
    if _INCOMPLETE[cache_key]:
        # Une panne ne prouve pas que le club est inconnu : ne pas la mémoriser.
        return None
    ttl = _CLUB_ID_TTL_S if club_id is not None else _CLUB_ID_NEG_TTL_S
    _CLUB_ID_CACHE[cache_key] = (time.monotonic(), club_id, ttl)
    return club_id


async def _fetch_club_events_uncached(
    sc_club_id: int,
    ds: str,
    de: str,
    stale_fallback: list[dict[str, Any]],
    club_key: tuple[str, str],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    page_size = 400
    complete = True
    _INCOMPLETE[club_key] = False
    for page in range(3):
        data = await _post_graphql(
            _QUERY_CLUB_EVENTS,
            {
                "clubId": sc_club_id,
                "ds": ds,
                "de": de,
                "limit": page_size,
                "offset": page * page_size,
            },
        )
        if not data:
            complete = False
            _INCOMPLETE[club_key] = True
            break
        page_events = [
            ev
            for ev in (
                data.get("competitions_event_detail_by_club_id_between_dates") or []
            )
            if isinstance(ev, dict)
        ]
        seen_ids = {str(ev.get("id")) for ev in events}
        events.extend(ev for ev in page_events if str(ev.get("id")) not in seen_ids)
        if len(page_events) < page_size:
            break
    else:
        # Trois pages pleines : résultat potentiellement tronqué.
        complete = False

    if not complete:
        # Un échec/troncature ne doit jamais faire régresser un cache complet existant.
        if stale_fallback and len(stale_fallback) > len(events):
            return stale_fallback
        if not events:
            _CLUB_EVENTS_CACHE[(sc_club_id, ds, de)] = (
                time.monotonic(),
                [],
                _POULE_STALE_RETRY_S,
            )
            return []
        return events

    _CLUB_EVENTS_CACHE[(sc_club_id, ds, de)] = (
        time.monotonic(),
        events,
        _CLUB_EVENTS_TTL_S,
    )
    return events


async def fetch_scorenco_club_events(
    club_name: str,
    postal_code: str = "",
    sample_poule_id: str = "",
    sample_team_name: str = "",
    date_start: str | None = None,
    date_end: str | None = None,
    poule_ids: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Récupère les événements Score'n'co d'un club FFBB (horaires confirmés à l'avance).

    Sans bornes explicites, interroge de J-14 à la fin de la saison (30 juin) : Score'n'co
    publie les calendriers et horaires validés bien avant la fenêtre glissante Meilisearch
    (~J+7), sans élargir la fenêtre passée du contrat existant.
    """
    if not _is_enabled():
        return []
    sc_club_id = await resolve_scorenco_club_id(
        club_name,
        postal_code=postal_code,
        sample_poule_id=sample_poule_id,
        sample_team_name=sample_team_name,
        poule_ids=poule_ids,
    )
    if sc_club_id is None:
        return []

    default_ds, default_de = scorenco_club_window()
    ds = date_start or default_ds
    de = date_end or default_de

    key = (sc_club_id, ds, de)
    now = time.monotonic()
    cached = _CLUB_EVENTS_CACHE.get(key)
    if cached and (now - cached[0]) < cached[2]:
        return cached[1]

    stale_fallback = cached[1] if cached else []
    inflight = _CLUB_EVENTS_INFLIGHT.get(key)
    if inflight is None:
        inflight = asyncio.create_task(
            _fetch_club_events_uncached(
                sc_club_id, ds, de, stale_fallback, _club_key(club_name, postal_code)
            )
        )
        _CLUB_EVENTS_INFLIGHT[key] = inflight
        try:
            return await inflight
        finally:
            if _CLUB_EVENTS_INFLIGHT.get(key) is inflight:
                _CLUB_EVENTS_INFLIGHT.pop(key, None)
    return await inflight
