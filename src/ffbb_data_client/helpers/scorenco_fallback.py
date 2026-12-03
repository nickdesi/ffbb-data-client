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
import time
import unicodedata
from datetime import datetime, timedelta
from typing import Any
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

_POULE_TTL_S = 900.0
_POULE_STALE_RETRY_S = 300.0
_CLUB_ID_TTL_S = 86400.0
_CLUB_ID_NEG_TTL_S = 1800.0
_CLUB_EVENTS_TTL_S = 900.0
_COOLDOWN_S = 300.0
_MAX_CONCURRENCY = 4

# pid -> (cached_at_monotonic, rencontres, ttl_seconds)
_POULE_CACHE: dict[str, tuple[float, list[dict[str, Any]], float]] = {}
_POULE_INFLIGHT: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
# (norm_club_name, dept) -> (cached_at_monotonic, club_id | None, ttl_seconds)
_CLUB_ID_CACHE: dict[tuple[str, str], tuple[float, int | None, float]] = {}
# (sc_club_id, ds, de) -> (cached_at_monotonic, events, ttl_seconds)
_CLUB_EVENTS_CACHE: dict[
    tuple[int, str, str], tuple[float, list[dict[str, Any]], float]
] = {}
_CLUB_EVENTS_INFLIGHT: dict[
    tuple[int, str, str], asyncio.Task[list[dict[str, Any]]]
] = {}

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
            team { name club { id name } }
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
query FfbbClubEvents($clubId: Int!, $ds: timestamptz!, $de: timestamptz!) {
  competitions_event_detail_by_club_id_between_dates(
    args: { id: $clubId, date_start: $ds, date_end: $de },
    order_by: { date: asc, time: asc },
    limit: 400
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


def _norm_label(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", str(text or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return _CLUB_NON_ALNUM_RE.sub(" ", ascii_text.upper()).strip()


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


def clear_scorenco_cache() -> None:
    """Vide les caches mémoire et réinitialise le circuit breaker (utile pour les tests)."""
    _POULE_CACHE.clear()
    _POULE_INFLIGHT.clear()
    _CLUB_ID_CACHE.clear()
    _CLUB_EVENTS_CACHE.clear()
    _CLUB_EVENTS_INFLIGHT.clear()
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
                    "logoEquipe1": "",
                    "logoEquipe2": "",
                    "date_rencontre": dt_iso,
                    "horaire": horaire,
                    "salle": salle_dict,
                    "location": location_str,
                }
            )
    return rencontres


async def _fetch_poule_uncached(
    pid: str, cid: str, stale_fallback: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    data = await _post_graphql(_QUERY_POULE, {"pat": f"%poule={pid}%"})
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

    parsed = _parse_poule_competition(chosen, pid, cid)
    _POULE_CACHE[pid] = (time.monotonic(), parsed, _POULE_TTL_S)
    return parsed


async def fetch_scorenco_poule_rencontres(
    poule_id: int | str, competition_id: int | str = ""
) -> list[dict[str, Any]]:
    """Récupère les rencontres d'une poule FFBB sur Score'n'co (avec horaires & salles)."""
    if not _is_enabled():
        return []
    pid = str(poule_id or "").strip()
    cid = str(competition_id or "").strip()
    if not pid:
        return []

    now = time.monotonic()
    cached = _POULE_CACHE.get(pid)
    if cached and (now - cached[0]) < cached[2]:
        return cached[1]

    stale_fallback = cached[1] if cached else []
    inflight = _POULE_INFLIGHT.get(pid)
    if inflight is None:
        inflight = asyncio.create_task(_fetch_poule_uncached(pid, cid, stale_fallback))
        _POULE_INFLIGHT[pid] = inflight
        try:
            return await inflight
        finally:
            if _POULE_INFLIGHT.get(pid) is inflight:
                _POULE_INFLIGHT.pop(pid, None)
    return await inflight


def _pick_club_candidate(
    candidates: list[dict[str, Any]], club_name: str, dept: str
) -> int | None:
    if not candidates:
        return None
    norm_target = _norm_label(club_name)

    def _dept(c: dict[str, Any]) -> str:
        d = c.get("department")
        return str(d.get("code") or "").strip() if isinstance(d, dict) else ""

    exact = [
        c for c in candidates if _norm_label(str(c.get("name") or "")) == norm_target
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


async def resolve_scorenco_club_id(
    club_name: str,
    postal_code: str = "",
    sample_poule_id: str = "",
    sample_team_name: str = "",
) -> int | None:
    """Résout génériquement l'ID club Score'n'co à partir du nom FFBB (+ département / poule)."""
    if not _is_enabled():
        return None
    clean_name = " ".join(str(club_name or "").split())
    if not clean_name:
        return None
    dept = str(postal_code or "").strip()[:2]
    cache_key = (_norm_label(clean_name), dept)
    now = time.monotonic()
    cached = _CLUB_ID_CACHE.get(cache_key)
    if (
        cached
        and (now - cached[0]) < cached[2]
        and (cached[1] is not None or not sample_poule_id)
    ):
        return cached[1]

    # 1. Recherche directe par nom (+ département)
    patterns = [clean_name]
    if " - " in clean_name:
        head = clean_name.split(" - ", 1)[0].strip()
        if len(head) >= 5:
            patterns.append(f"%{head}%")

    club_id: int | None = None
    for pat in patterns:
        data = await _post_graphql(_QUERY_FIND_CLUB, {"name": pat})
        if not data:
            continue
        candidates = [
            c
            for c in (data.get("clubs_club") or [])
            if isinstance(c, dict) and c.get("id")
        ]
        club_id = _pick_club_candidate(candidates, clean_name, dept)
        if club_id is not None:
            break

    # 2. Fallback déterministe via une poule FFBB connue du club (exact, zéro ambiguïté)
    if club_id is None and sample_poule_id and sample_team_name:
        data = await _post_graphql(_QUERY_POULE, {"pat": f"%poule={sample_poule_id}%"})
        target_team = _norm_label(sample_team_name)
        for comp in (data or {}).get("competitions_competition") or []:
            if extract_poule_id_from_fede_url(comp.get("fede_url")) != sample_poule_id:
                continue
            for rnd in comp.get("rounds") or []:
                for ev in rnd.get("events") or []:
                    for pt in ev.get("playing_teams") or []:
                        tis = pt.get("team_in_season") or {}
                        team = tis.get("team") or {} if isinstance(tis, dict) else {}
                        club = team.get("club") or {} if isinstance(team, dict) else {}
                        cname = _norm_label(str(club.get("name") or ""))
                        tname = _norm_label(str(team.get("name") or ""))
                        cid_val = club.get("id") if isinstance(club, dict) else None
                        if cid_val and (
                            (cname and (cname in target_team or target_team in cname))
                            or (
                                tname and (tname in target_team or target_team in tname)
                            )
                        ):
                            club_id = int(cid_val)
                            break
                    if club_id is not None:
                        break
                if club_id is not None:
                    break

    ttl = _CLUB_ID_TTL_S if club_id is not None else _CLUB_ID_NEG_TTL_S
    _CLUB_ID_CACHE[cache_key] = (time.monotonic(), club_id, ttl)
    return club_id


async def _fetch_club_events_uncached(
    sc_club_id: int, ds: str, de: str, stale_fallback: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    data = await _post_graphql(
        _QUERY_CLUB_EVENTS,
        {"clubId": sc_club_id, "ds": ds, "de": de},
    )
    if not data:
        if stale_fallback:
            _CLUB_EVENTS_CACHE[(sc_club_id, ds, de)] = (
                time.monotonic(),
                stale_fallback,
                _POULE_STALE_RETRY_S,
            )
        return stale_fallback
    events = [
        ev
        for ev in (data.get("competitions_event_detail_by_club_id_between_dates") or [])
        if isinstance(ev, dict)
    ]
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
) -> list[dict[str, Any]]:
    """Récupère les événements Score'n'co d'un club FFBB (toutes équipes, hors fenêtre J+7)."""
    if not _is_enabled():
        return []
    sc_club_id = await resolve_scorenco_club_id(
        club_name,
        postal_code=postal_code,
        sample_poule_id=sample_poule_id,
        sample_team_name=sample_team_name,
    )
    if sc_club_id is None:
        return []

    now_dt = datetime.now(_PARIS_TZ)
    ds = date_start or (now_dt - timedelta(days=14)).strftime("%Y-%m-%dT00:00:00Z")
    de = date_end or (now_dt + timedelta(days=90)).strftime("%Y-%m-%dT23:59:59Z")

    key = (sc_club_id, ds, de)
    now = time.monotonic()
    cached = _CLUB_EVENTS_CACHE.get(key)
    if cached and (now - cached[0]) < cached[2]:
        return cached[1]

    stale_fallback = cached[1] if cached else []
    inflight = _CLUB_EVENTS_INFLIGHT.get(key)
    if inflight is None:
        inflight = asyncio.create_task(
            _fetch_club_events_uncached(sc_club_id, ds, de, stale_fallback)
        )
        _CLUB_EVENTS_INFLIGHT[key] = inflight
        try:
            return await inflight
        finally:
            if _CLUB_EVENTS_INFLIGHT.get(key) is inflight:
                _CLUB_EVENTS_INFLIGHT.pop(key, None)
    return await inflight
