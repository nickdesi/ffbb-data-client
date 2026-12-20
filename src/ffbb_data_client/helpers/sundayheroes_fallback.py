"""Fallback et enrichissement national via l'API publique SundayHeroes.

SundayHeroes (``https://api.sundayheroes.net``) expose une API REST publique
(OpenAPI 3.0, sans authentification) couvrant l'ensemble des clubs de basketball
en France (Nationale, Régionale, Départementale) avec leurs phases successives
(Phase 1/2/3), horaires confirmés et salles géolocalisées.

Ce module respecte des garde-fous stricts :
- désactivable à tout moment via ``FFBB_ENABLE_SUNDAYHEROES=0`` ;
- concurrence bornée (sémaphore = 2) et timeouts courts ;
- caches LRU bornés avec TTL longs (+ cache négatif) ;
- disjoncteur 3 états (cooldown 5 min sur erreur réseau / 429 / 5xx) ;
- jamais d'écrasement des IDs, noms ou horaires non nuls officiels FFBB.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .scorenco_fallback import (
    _BoundedLRUCache,
    _norm_label,
    teams_match,
    teams_match_loose,
    teams_numeric_conflict,
)

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://api.sundayheroes.net"
_PARIS_TZ = ZoneInfo("Europe/Paris")
_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "ffbb-data-client-api/2.0",
}

_CLUB_ID_TTL_S = 86400.0
_CLUB_ID_NEG_TTL_S = 3600.0
_CLUB_TEAMS_TTL_S = 1800.0
_TEAM_GAMES_TTL_S = 900.0
_COOLDOWN_S = 300.0
_MAX_CONCURRENCY = 2
_MAX_TEAMS_PER_CLUB = 14
_TRAILING_TEAM_NUM_RE = re.compile(r"(?:^|\s|-)0*(\d{1,2})$")

_CLUB_ID_CACHE: _BoundedLRUCache[
    tuple[str, str, str], tuple[float, str | None, float]
] = _BoundedLRUCache(maxsize=512)
_CLUB_TEAMS_CACHE: _BoundedLRUCache[str, tuple[float, list[dict[str, Any]], float]] = (
    _BoundedLRUCache(maxsize=512)
)
_TEAM_GAMES_CACHE: _BoundedLRUCache[str, tuple[float, list[dict[str, Any]], float]] = (
    _BoundedLRUCache(maxsize=1024)
)

_STATE: dict[str, Any] = {
    "unavailable_until": 0.0,
    "half_open_probe": False,
}
_CLIENT: httpx.AsyncClient | None = None
_SEM: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def is_sundayheroes_enabled() -> bool:
    """Retourne True sauf si ``FFBB_ENABLE_SUNDAYHEROES`` est explicitement désactivé."""
    return os.getenv("FFBB_ENABLE_SUNDAYHEROES", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _base_url() -> str:
    return os.getenv("FFBB_SUNDAYHEROES_BASE_URL", _DEFAULT_BASE_URL).rstrip("/")


def _get_client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            headers=_HEADERS,
            timeout=httpx.Timeout(connect=4.0, read=6.0, write=4.0, pool=4.0),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            follow_redirects=False,
        )
    return _CLIENT


async def aclose() -> None:
    """Ferme proprement le client HTTP partagé."""
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _get_semaphore() -> asyncio.Semaphore:
    global _SEM
    loop = asyncio.get_running_loop()
    if _SEM is None or _SEM[0] is not loop:
        _SEM = (loop, asyncio.Semaphore(_MAX_CONCURRENCY))
    return _SEM[1]


def _trip_circuit() -> None:
    _STATE["unavailable_until"] = time.monotonic() + _COOLDOWN_S


async def _request_json(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> Any:
    """Effectue une requête JSON bornée et protégée par le disjoncteur 3 états."""
    sem = _get_semaphore()
    async with sem:
        now = time.monotonic()
        unavailable_until = float(_STATE["unavailable_until"])
        if now < unavailable_until:
            return None

        is_half_open = unavailable_until > 0.0
        if is_half_open:
            if _STATE["half_open_probe"]:
                return None
            _STATE["half_open_probe"] = True

        url = f"{_base_url()}{path}"
        try:
            client = _get_client()
            resp = await client.request(method, url, json=json_body)
        except Exception as exc:
            logger.debug("SundayHeroes request failed %s %s: %s", method, path, exc)
            _trip_circuit()
            return None
        finally:
            if is_half_open:
                _STATE["half_open_probe"] = False

        if resp.status_code == 200:
            _STATE["unavailable_until"] = 0.0
            try:
                return resp.json()
            except ValueError:
                return None
        if resp.status_code == 404:
            _STATE["unavailable_until"] = 0.0
            return None
        if resp.status_code == 429 or resp.status_code >= 500:
            _trip_circuit()
        return None


def _email_local_upper(club: dict[str, Any]) -> str:
    email = str(club.get("email") or "").strip()
    if "@" not in email:
        return ""
    return email.split("@", 1)[0].strip().upper()


def _club_postal(club: dict[str, Any]) -> str:
    loc = club.get("location")
    if isinstance(loc, dict):
        return str(loc.get("postalCode") or "").strip()
    return ""


def _pick_matching_club(
    candidates: list[dict[str, Any]],
    club_name: str,
    *,
    club_code: str = "",
    postal_code: str = "",
) -> dict[str, Any] | None:
    """Sélectionne un club SundayHeroes sans ambiguïté."""
    code_up = club_code.strip().upper()
    cp = postal_code.strip()
    norm_name = _norm_label(club_name)

    if code_up:
        code_hits = [
            c
            for c in candidates
            if isinstance(c, dict) and _email_local_upper(c) == code_up
        ]
        if len(code_hits) == 1:
            return code_hits[0]

    exact_name = [
        c
        for c in candidates
        if isinstance(c, dict) and _norm_label(str(c.get("name") or "")) == norm_name
    ]
    if cp and exact_name:
        exact_cp = [c for c in exact_name if _club_postal(c) == cp]
        if len(exact_cp) == 1:
            return exact_cp[0]
    if len(exact_name) == 1:
        cand_cp = _club_postal(exact_name[0])
        if not cp or not cand_cp or cand_cp == cp:
            return exact_name[0]

    if cp:
        fuzzy_cp = [
            c
            for c in candidates
            if isinstance(c, dict)
            and _club_postal(c) == cp
            and teams_match(str(c.get("name") or ""), club_name)
        ]
        if len(fuzzy_cp) == 1:
            return fuzzy_cp[0]

    return None


async def resolve_sundayheroes_club_id(
    club_name: str,
    *,
    club_code: str = "",
    postal_code: str = "",
) -> str | None:
    """Résout l'ObjectId SundayHeroes d'un club FFBB avec cache positif/négatif."""
    if not is_sundayheroes_enabled():
        return None
    clean_name = club_name.strip()
    if not clean_name:
        return None

    cache_key = (
        _norm_label(clean_name),
        club_code.strip().upper(),
        postal_code.strip(),
    )
    now = time.monotonic()
    cached = _CLUB_ID_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < cached[2]:
        return cached[1]

    data = await _request_json(
        "POST",
        "/club/search",
        json_body={
            "term": clean_name,
            "sport": "Basketball",
            "countryCode": "FR",
            "limit": 8,
        },
    )
    if not isinstance(data, list):
        return cached[1] if cached is not None else None

    matched = _pick_matching_club(
        data, clean_name, club_code=club_code, postal_code=postal_code
    )
    sh_id = str(matched.get("id") or "").strip() if isinstance(matched, dict) else ""
    result: str | None = sh_id or None
    ttl = _CLUB_ID_TTL_S if result else _CLUB_ID_NEG_TTL_S
    _CLUB_ID_CACHE[cache_key] = (time.monotonic(), result, ttl)
    return result


async def _fetch_club_teams(sh_club_id: str) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _CLUB_TEAMS_CACHE.get(sh_club_id)
    if cached is not None and (now - cached[0]) < cached[2]:
        return cached[1]

    data = await _request_json("GET", f"/club/{sh_club_id}/teams")
    if not isinstance(data, list):
        return cached[1] if cached is not None else []
    teams = [t for t in data if isinstance(t, dict) and t.get("id")]
    _CLUB_TEAMS_CACHE[sh_club_id] = (time.monotonic(), teams, _CLUB_TEAMS_TTL_S)
    return teams


async def _fetch_team_games(sh_team_id: str) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _TEAM_GAMES_CACHE.get(sh_team_id)
    if cached is not None and (now - cached[0]) < cached[2]:
        return cached[1]

    data = await _request_json("GET", f"/team/{sh_team_id}/games")
    if not isinstance(data, list):
        return cached[1] if cached is not None else []
    games = [g for g in data if isinstance(g, dict) and g.get("id")]
    _TEAM_GAMES_CACHE[sh_team_id] = (time.monotonic(), games, _TEAM_GAMES_TTL_S)
    return games


def _format_team_label(team: Any) -> str:
    if not isinstance(team, dict):
        return ""
    name = str(team.get("name") or "").strip()
    if not name:
        return ""
    raw_num = team.get("number")
    if isinstance(raw_num, int) and raw_num > 0:
        m_num = _TRAILING_TEAM_NUM_RE.search(name)
        if not m_num or int(m_num.group(1)) != raw_num:
            return f"{name} - {raw_num}"
    return name


def _format_venue_location(venue: Any) -> str:
    if not isinstance(venue, dict):
        return ""
    name = str(venue.get("name") or "").strip()
    loc = venue.get("location")
    street = ""
    cp = ""
    city = ""
    if isinstance(loc, dict):
        street = str(loc.get("street") or "").strip()
        cp = str(loc.get("postalCode") or "").strip()
        city = str(loc.get("city") or "").strip()
    city_part = " ".join(p for p in (cp, city) if p)
    parts = [p for p in (name, street, city_part) if p]
    return ", ".join(parts)


def _belongs_to_club(
    team: Any,
    sh_club_id: str,
    club_code: str,
    club_name: str,
) -> bool:
    if not isinstance(team, dict):
        return False
    club = team.get("club")
    if isinstance(club, dict):
        cid = str(club.get("id") or "").strip()
        if sh_club_id and cid and cid == sh_club_id:
            return True
        if club_code and _email_local_upper(club) == club_code.strip().upper():
            return True
    team_name = str(team.get("name") or "")
    club_label = str(club.get("name") or "") if isinstance(club, dict) else ""
    return bool(
        (club_label and teams_match(club_label, club_name))
        or (team_name and teams_match(team_name, club_name))
    )


def normalize_sundayheroes_game(
    game: dict[str, Any],
    *,
    sh_club_id: str,
    club_name: str,
    club_code: str = "",
) -> dict[str, Any] | None:
    """Convertit un match brut SundayHeroes en dict normalisé aligné sur clubs.py."""
    gid = str(game.get("id") or "").strip()
    start_ts = game.get("startTime")
    if not gid or not isinstance(start_ts, (int, float)) or start_ts <= 0:
        return None

    dt_paris = datetime.fromtimestamp(float(start_ts), _PARIS_TZ)
    d_iso = dt_paris.strftime("%Y-%m-%d")
    hhmm_raw = dt_paris.strftime("%H:%M")
    hhmm = "" if hhmm_raw == "00:00" else hhmm_raw

    t1 = game.get("team1")
    t2 = game.get("team2")
    label1 = _format_team_label(t1)
    label2 = _format_team_label(t2)
    if not label1 or not label2:
        return None

    m1 = _belongs_to_club(t1, sh_club_id, club_code, club_name)
    m2 = _belongs_to_club(t2, sh_club_id, club_code, club_name)
    if not m1 and not m2:
        return None
    is_home = bool(m1)
    team_label = label1 if is_home else label2
    opp_label = label2 if is_home else label1

    raw_group = game.get("group")
    group: dict[str, Any] = raw_group if isinstance(raw_group, dict) else {}
    raw_comp = group.get("competition")
    comp: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
    raw_phase = group.get("phase")
    phase: dict[str, Any] = raw_phase if isinstance(raw_phase, dict) else {}
    competition = str(phase.get("name") or comp.get("name") or "").strip()
    poule = str(group.get("name") or "").strip()

    s1 = game.get("team1Score")
    s2 = game.get("team2Score")
    s1_int = (
        int(s1) if isinstance(s1, (int, float)) and not isinstance(s1, bool) else None
    )
    s2_int = (
        int(s2) if isinstance(s2, (int, float)) and not isinstance(s2, bool) else None
    )
    is_played = bool(game.get("played")) and s1_int is not None and s2_int is not None

    return {
        "id": gid,
        "date_iso": d_iso,
        "time": hhmm,
        "is_home": is_home,
        "team_label": team_label,
        "opp_label": opp_label,
        "location": _format_venue_location(game.get("venue")),
        "competition": competition,
        "poule": poule,
        "phase_code": str(phase.get("phaseCode") or "").strip(),
        "is_played": is_played,
        "score_e1": s1_int if is_played else None,
        "score_e2": s2_int if is_played else None,
    }


def _select_active_teams(
    teams: list[dict[str, Any]],
    *,
    max_teams: int,
) -> list[dict[str, Any]]:
    # Priorise les équipes ayant un prochain match programmé afin de limiter le trafic.
    ordered = sorted(
        teams,
        key=lambda t: (
            0 if isinstance(t.get("nextGameTime"), (int, float)) else 1,
            float(t.get("nextGameTime") or 0.0),
        ),
    )
    return ordered[:max_teams]


async def fetch_sundayheroes_club_games(
    club_name: str,
    *,
    club_code: str = "",
    postal_code: str = "",
    date_min_iso: str = "",
    date_max_iso: str = "",
    max_teams: int = _MAX_TEAMS_PER_CLUB,
) -> list[dict[str, Any]]:
    """Récupère les matchs normalisés d'un club français via SundayHeroes."""
    if not is_sundayheroes_enabled():
        return []

    sh_club_id = await resolve_sundayheroes_club_id(
        club_name, club_code=club_code, postal_code=postal_code
    )
    if not sh_club_id:
        return []

    teams = await _fetch_club_teams(sh_club_id)
    if not teams:
        return []

    selected = _select_active_teams(teams, max_teams=max_teams)
    raw_batches = await asyncio.gather(
        *(_fetch_team_games(str(t["id"])) for t in selected),
        return_exceptions=True,
    )

    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for batch in raw_batches:
        if not isinstance(batch, list):
            continue
        for game in batch:
            gid = str(game.get("id") or "")
            if not gid or gid in seen_ids:
                continue
            item = normalize_sundayheroes_game(
                game,
                sh_club_id=sh_club_id,
                club_name=club_name,
                club_code=club_code,
            )
            if item is None:
                continue
            d_iso = str(item["date_iso"])
            if (date_min_iso and d_iso < date_min_iso) or (
                date_max_iso and d_iso > date_max_iso
            ):
                continue
            seen_ids.add(gid)
            normalized.append(item)
    return normalized


def sundayheroes_card_match(card: dict[str, Any], sh_game: dict[str, Any]) -> int:
    """Score d'appariement strict entre une carte ``clubs.py`` et un match SundayHeroes."""
    if card.get("dateISO") != sh_game.get("date_iso"):
        return 0
    if bool(card.get("isHome")) != bool(sh_game.get("is_home")):
        return 0

    card_team = str(card.get("team") or "")
    card_opp = str(card.get("opponent") or "")
    sh_team = str(sh_game.get("team_label") or "")
    sh_opp = str(sh_game.get("opp_label") or "")
    if teams_numeric_conflict(card_team, sh_team) or teams_numeric_conflict(
        card_opp, sh_opp
    ):
        return 0

    team_score = (
        2
        if teams_match(card_team, sh_team)
        else (1 if teams_match_loose(card_team, sh_team) else 0)
    )
    opp_score = (
        2
        if teams_match(card_opp, sh_opp)
        else (1 if teams_match_loose(card_opp, sh_opp) else 0)
    )
    if team_score and opp_score:
        return team_score + opp_score
    return 0
