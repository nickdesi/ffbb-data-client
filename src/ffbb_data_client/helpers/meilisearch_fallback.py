"""Requêtes Meilisearch exactes, utilisées quand Directus est coupé par le WAF BunnyCDN."""

from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import logging
import os
import re
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..config import (
    DEFAULT_FALLBACK_MEILISEARCH_TOKEN,
    ENV_MEILISEARCH_TOKEN,
    MEILISEARCH_BASE_URL,
    MEILISEARCH_INDEX_COMPETITIONS,
    MEILISEARCH_INDEX_ENGAGEMENTS,
    MEILISEARCH_INDEX_ORGANISMES,
    MEILISEARCH_INDEX_RENCONTRES,
    MEILISEARCH_INDEX_SALLES,
)
from ..utils.input_validation import escape_meilisearch_value
from .http_requests_utils import http_post_json_async
from .poule_archive import (
    archive_rencontres,
    load_archived_rencontre_by_id,
    load_archived_rencontres,
)
from .scorenco_fallback import (
    _significant_tokens,
    _token_stem_hit,
    fetch_scorenco_poule_rencontres,
    scorenco_poule_incomplete,
    scorenco_poule_names,
    teams_match,
    teams_match_loose,
    teams_numeric_conflict,
)

logger = logging.getLogger(__name__)

_POULE_TO_COMP_CACHE: dict[str, tuple[str, str]] = {}
_POULE_COMP_INDEX_BUILT_AT = 0.0
_POULE_COMP_INDEX_TTL_S = 21600.0
_POULE_COMP_INDEX_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
# pid -> (cached_at_monotonic, rencontres, ttl_seconds)
_SPORTSREGIONS_CACHE: OrderedDict[str, tuple[float, list[dict[str, Any]], float]] = (
    OrderedDict()
)
_SPORTSREGIONS_CACHE_MAX = 512


def _set_sportsregions_cache(
    pid: str, entry: tuple[float, list[dict[str, Any]], float]
) -> None:
    """Insère une entrée SportsRegions en bornant le cache par éviction LRU."""
    if pid in _SPORTSREGIONS_CACHE:
        _SPORTSREGIONS_CACHE.move_to_end(pid)
    _SPORTSREGIONS_CACHE[pid] = entry
    while len(_SPORTSREGIONS_CACHE) > _SPORTSREGIONS_CACHE_MAX:
        _SPORTSREGIONS_CACHE.popitem(last=False)


_SPORTSREGIONS_TTL_S = 900.0
_SPORTSREGIONS_STALE_RETRY_S = 300.0
_SPORTSREGIONS_COOLDOWN_S = 300.0
_SPORTSREGIONS_MAX_CONCURRENCY = 2
_SPORTSREGIONS_STATE: dict[str, Any] = {
    "unavailable_until": 0.0,
    "half_open_probe": False,
}
_SPORTSREGIONS_CLIENT: httpx.AsyncClient | None = None
_SPORTSREGIONS_INFLIGHT: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
_SPORTSREGIONS_SEM: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
_SR_TABLE_RE = re.compile(r"<table[^>]*>(.*?)</table>", re.S | re.I)
_SR_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_SR_CELL_RE = re.compile(r"<t[hd][^>]*>(.*?)</t[hd]>", re.S | re.I)
_SR_TAG_RE = re.compile(r"<[^>]+>")
_SR_DATE_RE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_SR_SALLE_RE = re.compile(r"/salle/salle-(\d+)", re.I)


_TEAM_NUMBER_RE = re.compile(r"\s*-\s*\d+$")


def _norm_team(name: str) -> str:
    return " ".join(str(name or "").upper().split())


def _get_sportsregions_client() -> httpx.AsyncClient:
    """Client HTTPX partagé en keep-alive pour éviter une résolution DNS par requête."""
    global _SPORTSREGIONS_CLIENT
    if _SPORTSREGIONS_CLIENT is None or _SPORTSREGIONS_CLIENT.is_closed:
        _SPORTSREGIONS_CLIENT = httpx.AsyncClient(
            timeout=5.0,
            follow_redirects=True,
            limits=httpx.Limits(
                max_keepalive_connections=4,
                max_connections=8,
                keepalive_expiry=60.0,
            ),
            headers={"User-Agent": "Mozilla/5.0 (compatible; ffbb-data-client/1.0)"},
        )
    return _SPORTSREGIONS_CLIENT


async def aclose_sportsregions_client() -> None:
    """Ferme proprement le client HTTPX partagé SportsRegions."""
    global _SPORTSREGIONS_CLIENT
    if _SPORTSREGIONS_CLIENT is not None and not _SPORTSREGIONS_CLIENT.is_closed:
        await _SPORTSREGIONS_CLIENT.aclose()
    _SPORTSREGIONS_CLIENT = None


def _get_sportsregions_semaphore() -> asyncio.Semaphore:
    global _SPORTSREGIONS_SEM
    loop = asyncio.get_running_loop()
    if _SPORTSREGIONS_SEM is None or _SPORTSREGIONS_SEM[0] is not loop:
        _SPORTSREGIONS_SEM = (loop, asyncio.Semaphore(_SPORTSREGIONS_MAX_CONCURRENCY))
    return _SPORTSREGIONS_SEM[1]


def _copy_rencontres(
    items: list[dict[str, Any]], competition_id: str
) -> list[dict[str, Any]]:
    if not competition_id:
        return [dict(item) for item in items]
    return [{**item, "competitionId": competition_id} for item in items]


def _parse_sportsregions_html(pid: str, page_html: str) -> list[dict[str, Any]]:
    tables = _SR_TABLE_RE.findall(page_html)
    if not tables:
        return []

    parsed: list[dict[str, Any]] = []
    current_date_iso = "1970-01-01"
    for row_html in _SR_ROW_RE.findall(tables[0]):
        raw_cells = _SR_CELL_RE.findall(row_html)
        cells = [
            " ".join(html_lib.unescape(_SR_TAG_RE.sub(" ", c)).split())
            for c in raw_cells
        ]
        if len(cells) == 1:
            m_date = _SR_DATE_RE.match(cells[0])
            if m_date:
                dd, mm, yyyy = m_date.groups()
                current_date_iso = f"{yyyy}-{mm}-{dd}"
            continue
        if len(cells) >= 6 and cells[1].isdigit():
            jour = cells[1]
            t1 = cells[2]
            s1 = cells[3]
            s2 = cells[4]
            t2 = cells[5]
            if not t1 or not t2:
                continue
            joue = 1 if (s1.isdigit() and s2.isdigit()) else 0
            sig = hashlib.sha256(
                f"{pid}:{jour}:{_norm_team(t1)}:{_norm_team(t2)}".encode()
            ).hexdigest()[:12]
            item: dict[str, Any] = {
                "id": f"sr_{pid}_{sig}",
                "numero": "",
                "numeroJournee": jour,
                "idPoule": pid,
                "competitionId": "",
                "resultatEquipe1": s1 if joue else "",
                "resultatEquipe2": s2 if joue else "",
                "joue": joue,
                "nomEquipe1": t1,
                "nomEquipe2": t2,
                "logoEquipe1": "",
                "logoEquipe2": "",
                "date_rencontre": f"{current_date_iso}T00:00:00",
            }
            m_salle = _SR_SALLE_RE.search(row_html)
            if m_salle:
                item["_salle_id"] = m_salle.group(1)
            parsed.append(item)
    return parsed


async def _fetch_sportsregions_uncached(
    pid: str,
    stale_fallback: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Exécute la requête réseau bornée par sémaphore + circuit breaker 3 états."""
    sem = _get_sportsregions_semaphore()
    async with sem:
        now = time.monotonic()
        # Double-check du cache et du circuit après attente du sémaphore
        cached = _SPORTSREGIONS_CACHE.get(pid)
        if cached and (now - cached[0]) < cached[2]:
            return cached[1]

        unavailable_until = float(_SPORTSREGIONS_STATE["unavailable_until"])
        if now < unavailable_until:
            return stale_fallback

        is_half_open = unavailable_until > 0.0
        if is_half_open:
            if _SPORTSREGIONS_STATE["half_open_probe"]:
                return stale_fallback
            _SPORTSREGIONS_STATE["half_open_probe"] = True

        base_url = os.getenv(
            "FFBB_SPORTSREGIONS_BASE_URL", "https://www.gerzatbasket.com"
        ).rstrip("/")
        url = f"{base_url}/ffbb/poules/{pid}"

        try:
            client = _get_sportsregions_client()
            resp = await client.get(url)
        except Exception:
            _SPORTSREGIONS_STATE["unavailable_until"] = (
                time.monotonic() + _SPORTSREGIONS_COOLDOWN_S
            )
            return stale_fallback
        finally:
            if is_half_open:
                _SPORTSREGIONS_STATE["half_open_probe"] = False

        checked_at = time.monotonic()
        if resp.status_code == 200:
            _SPORTSREGIONS_STATE["unavailable_until"] = 0.0
            parsed = _parse_sportsregions_html(pid, resp.text)
            _set_sportsregions_cache(pid, (checked_at, parsed, _SPORTSREGIONS_TTL_S))
            return parsed

        if resp.status_code == 404:
            # Un 404 est normal pour toute poule hors périmètre du site club (National, Régional, hors 63) :
            # cache négatif par poule (ou prolongation du stale) sans ouvrir le disjoncteur global.
            retry_ttl = (
                _SPORTSREGIONS_STALE_RETRY_S if stale_fallback else _SPORTSREGIONS_TTL_S
            )
            _set_sportsregions_cache(pid, (checked_at, stale_fallback, retry_ttl))
            if is_half_open:
                _SPORTSREGIONS_STATE["unavailable_until"] = (
                    checked_at + _SPORTSREGIONS_COOLDOWN_S
                )
            return stale_fallback

        # 429 / 5xx / autres erreurs amont : ouverture immédiate du circuit global
        _SPORTSREGIONS_STATE["unavailable_until"] = (
            checked_at + _SPORTSREGIONS_COOLDOWN_S
        )
        return stale_fallback


async def fetch_sportsregions_poule_rencontres(
    poule_id: str,
    competition_id: str = "",
) -> list[dict[str, Any]]:
    """Récupère l'ensemble des journées (J1..Jn) d'une poule via la passerelle SportsRegions."""
    if os.getenv("FFBB_ENABLE_SPORTSREGIONS", "1").lower() in ("0", "false", "no"):
        return []
    pid = str(poule_id).strip()
    if not pid.isdigit():
        return []

    now = time.monotonic()
    cached = _SPORTSREGIONS_CACHE.get(pid)
    if cached and (now - cached[0]) < cached[2]:
        return _copy_rencontres(cached[1], competition_id)

    stale_fallback = cached[1] if (cached and cached[1]) else []

    unavailable_until = float(_SPORTSREGIONS_STATE["unavailable_until"])
    if now < unavailable_until:
        return _copy_rencontres(stale_fallback, competition_id)
    if unavailable_until > 0.0 and _SPORTSREGIONS_STATE["half_open_probe"]:
        return _copy_rencontres(stale_fallback, competition_id)

    inflight = _SPORTSREGIONS_INFLIGHT.get(pid)
    if inflight is None or inflight.done():
        inflight = asyncio.create_task(
            _fetch_sportsregions_uncached(pid, stale_fallback)
        )
        _SPORTSREGIONS_INFLIGHT[pid] = inflight
        try:
            result = await inflight
        finally:
            if _SPORTSREGIONS_INFLIGHT.get(pid) is inflight:
                _SPORTSREGIONS_INFLIGHT.pop(pid, None)
    else:
        result = await inflight

    return _copy_rencontres(result, competition_id)


_SR_COMP_CACHE: OrderedDict[str, tuple[float, list[tuple[int, str, str]], float]] = (
    OrderedDict()
)
_SR_COMP_CACHE_MAX = 256
_SR_COMP_TTL_S = 1800.0
_SR_PHASE_TEAMS_CACHE: OrderedDict[
    tuple[str, tuple[str, ...]], tuple[float, list[dict[str, Any]], float]
] = OrderedDict()
_SR_PHASE_TEAMS_CACHE_MAX = 256
_SR_PHASE_BLOCK_RE = re.compile(
    r'<div[^>]*class="[^"]*niveau-competition-ffbb[^"]*"[^>]*>(.*?)</div>\s*</div>',
    re.S | re.I,
)
_SR_PHASE_NUM_RE = re.compile(r"phase\s*(\d+)", re.I)
_SR_POULE_LINK_RE = re.compile(
    r'<a[^>]*href="[^"]*/ffbb/poules/(\d+)"[^>]*>(.*?)</a>',
    re.S | re.I,
)


def _set_bounded_cache(
    cache: OrderedDict[Any, Any], key: Any, entry: Any, max_size: int
) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = entry
    while len(cache) > max_size:
        cache.popitem(last=False)


def _parse_sportsregions_competition_phases(
    page_html: str,
) -> list[tuple[int, str, str]]:
    """Extrait les couples ``(phase_num, poule_id, poule_label)`` d'une page compétition."""
    results: list[tuple[int, str, str]] = []
    seen_pids: set[str] = set()
    for block in _SR_PHASE_BLOCK_RE.findall(page_html):
        m_phase = _SR_PHASE_NUM_RE.search(_SR_TAG_RE.sub(" ", block[:400]))
        if not m_phase:
            continue
        phase_num = int(m_phase.group(1))
        for pid, raw_label in _SR_POULE_LINK_RE.findall(block):
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            label = " ".join(html_lib.unescape(_SR_TAG_RE.sub(" ", raw_label)).split())
            results.append((phase_num, pid, label))
    return results


def _match_sr_team_number(raw_name: str, norm_club: str) -> str | None:
    """Retourne le numéro d'équipe si ``raw_name`` appartient strictement à ``norm_club``."""
    norm = _norm_team(raw_name)
    if not norm or not norm_club:
        return None
    if norm == norm_club:
        return "1"
    if norm.startswith(f"{norm_club} - "):
        suffix = norm[len(norm_club) + 3 :].strip()
        return suffix if suffix.isdigit() else "1"
    return None


async def _fetch_sportsregions_competition_phases(
    comp_id: str,
) -> list[tuple[int, str, str]]:
    """Récupère les poules par phase d'une compétition via SportsRegions (cache 30 min)."""
    cid = str(comp_id).strip()
    if not cid.isdigit():
        return []
    now = time.monotonic()
    cached = _SR_COMP_CACHE.get(cid)
    if cached and (now - cached[0]) < cached[2]:
        return cached[1]
    if now < float(_SPORTSREGIONS_STATE["unavailable_until"]):
        return cached[1] if cached else []

    sem = _get_sportsregions_semaphore()
    async with sem:
        now = time.monotonic()
        cached = _SR_COMP_CACHE.get(cid)
        if cached and (now - cached[0]) < cached[2]:
            return cached[1]
        if now < float(_SPORTSREGIONS_STATE["unavailable_until"]):
            return cached[1] if cached else []
        base_url = os.getenv(
            "FFBB_SPORTSREGIONS_BASE_URL", "https://www.gerzatbasket.com"
        ).rstrip("/")
        url = f"{base_url}/ffbb/competitions/competition-{cid}"
        try:
            client = _get_sportsregions_client()
            resp = await client.get(url)
        except Exception:
            _SPORTSREGIONS_STATE["unavailable_until"] = (
                time.monotonic() + _SPORTSREGIONS_COOLDOWN_S
            )
            return cached[1] if cached else []

        checked_at = time.monotonic()
        if resp.status_code == 200:
            _SPORTSREGIONS_STATE["unavailable_until"] = 0.0
            parsed = _parse_sportsregions_competition_phases(resp.text)
            _set_bounded_cache(
                _SR_COMP_CACHE,
                cid,
                (checked_at, parsed, _SR_COMP_TTL_S),
                _SR_COMP_CACHE_MAX,
            )
            return parsed
        if resp.status_code == 404:
            # Normal hors périmètre du site club : cache négatif sans ouvrir le circuit.
            _set_bounded_cache(
                _SR_COMP_CACHE,
                cid,
                (checked_at, [], _SR_COMP_TTL_S),
                _SR_COMP_CACHE_MAX,
            )
            return []
        _SPORTSREGIONS_STATE["unavailable_until"] = (
            checked_at + _SPORTSREGIONS_COOLDOWN_S
        )
        return cached[1] if cached else []


async def discover_sportsregions_club_phase_teams(
    club_name: str,
    existing_teams: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Découvre les engagements de phases ultérieures absents de Meilisearch via SportsRegions.

    Ne cible que les compétitions départementales de Phase 1 déjà connues pour le club
    et n'inspecte que les poules de numéro de phase strictement supérieur à la phase max connue.
    """
    if os.getenv("FFBB_ENABLE_SPORTSREGIONS", "1").lower() in ("0", "false", "no"):
        return []
    norm_club = _norm_team(club_name)
    if not norm_club or not existing_teams:
        return []

    known_pids = {
        str(t.get("poule_id") or "").strip()
        for t in existing_teams
        if str(t.get("poule_id") or "").strip()
    }
    cache_key = (norm_club, tuple(sorted(known_pids)))
    now = time.monotonic()
    cached = _SR_PHASE_TEAMS_CACHE.get(cache_key)
    if cached and (now - cached[0]) < cached[2]:
        return [dict(item) for item in cached[1]]

    # Détermine la phase maximale déjà connue par libellé de compétition de base.
    max_phase_by_base: dict[str, int] = {}
    base_comps: list[tuple[str, str]] = []
    seen_base_ids: set[str] = set()
    for t in existing_teams:
        comp_name = str(t.get("competition") or "").strip()
        comp_id = str(t.get("competition_id") or "").strip()
        comp_lower = comp_name.lower()
        if "départemental" not in comp_lower and "departemental" not in comp_lower:
            continue
        m_phase = _SR_PHASE_NUM_RE.search(comp_name)
        base_name = re.sub(r"\s*-\s*phase\s*\d+\s*$", "", comp_name, flags=re.I).strip()
        base_key = _norm_team(base_name)
        phase_num = int(m_phase.group(1)) if m_phase else 1
        if phase_num > max_phase_by_base.get(base_key, 0):
            max_phase_by_base[base_key] = phase_num
        if not m_phase and comp_id.isdigit() and comp_id not in seen_base_ids:
            seen_base_ids.add(comp_id)
            base_comps.append((comp_id, base_name))

    if not base_comps:
        return []

    discovered: list[dict[str, Any]] = []
    seen_new_pids: set[str] = set()
    for base_cid, base_name in base_comps:
        min_phase = max_phase_by_base.get(_norm_team(base_name), 1)
        phases = await _fetch_sportsregions_competition_phases(base_cid)
        candidates = [
            (phase_num, pid, label)
            for phase_num, pid, label in phases
            if phase_num > min_phase
            and pid not in known_pids
            and pid not in seen_new_pids
        ]
        if not candidates:
            continue
        poule_rows = await asyncio.gather(
            *(fetch_sportsregions_poule_rencontres(pid) for _, pid, _ in candidates),
            return_exceptions=True,
        )
        for (phase_num, pid, label), rows in zip(candidates, poule_rows, strict=False):
            if not isinstance(rows, list) or not rows:
                continue
            team_number: str | None = None
            for row in rows:
                for key in ("nomEquipe1", "nomEquipe2"):
                    matched = _match_sr_team_number(str(row.get(key) or ""), norm_club)
                    if matched is not None:
                        team_number = matched
                        break
                if team_number is not None:
                    break
            if team_number is None:
                continue
            seen_new_pids.add(pid)
            discovered.append(
                {
                    "engagement_id": "",
                    "team_number": team_number,
                    "competition": f"{base_name} - Phase {phase_num}",
                    "competition_id": base_cid,
                    "poule_id": pid,
                    "poule_nom": label,
                    "source": "sportsregions",
                }
            )

    _set_bounded_cache(
        _SR_PHASE_TEAMS_CACHE,
        cache_key,
        (time.monotonic(), discovered, _SR_COMP_TTL_S),
        _SR_PHASE_TEAMS_CACHE_MAX,
    )
    return [dict(item) for item in discovered]


def register_poule_competition(
    poule_id: int | str, competition_id: int | str, poule_nom: str = ""
) -> None:
    """Enregistre la correspondance poule_id -> (competition_id, poule_nom)."""
    pid = str(poule_id).strip()
    cid = str(competition_id).strip()
    if pid and cid:
        _POULE_TO_COMP_CACHE[pid] = (cid, str(poule_nom or "").strip())


def _get_poule_comp_lock() -> asyncio.Lock:
    global _POULE_COMP_INDEX_LOCK
    loop = asyncio.get_running_loop()
    if _POULE_COMP_INDEX_LOCK is None or _POULE_COMP_INDEX_LOCK[0] is not loop:
        _POULE_COMP_INDEX_LOCK = (loop, asyncio.Lock())
    return _POULE_COMP_INDEX_LOCK[1]


def clear_poule_competition_cache() -> None:
    """Vide le cache poule_id -> competition_id (utile pour les tests)."""
    global _POULE_COMP_INDEX_BUILT_AT
    _POULE_TO_COMP_CACHE.clear()
    _POULE_COMP_INDEX_BUILT_AT = 0.0


async def _ensure_poule_competition_cached(pid: str) -> tuple[str, str] | None:
    """Résout poule_id -> (competition_id, poule_nom) à froid via ffbbserver_competitions."""
    global _POULE_COMP_INDEX_BUILT_AT
    cached = _POULE_TO_COMP_CACHE.get(pid)
    if cached:
        return cached
    now = time.monotonic()
    if (
        _POULE_COMP_INDEX_BUILT_AT
        and (now - _POULE_COMP_INDEX_BUILT_AT) < _POULE_COMP_INDEX_TTL_S
    ):
        return None
    async with _get_poule_comp_lock():
        cached = _POULE_TO_COMP_CACHE.get(pid)
        if cached:
            return cached
        now = time.monotonic()
        if (
            _POULE_COMP_INDEX_BUILT_AT
            and (now - _POULE_COMP_INDEX_BUILT_AT) < _POULE_COMP_INDEX_TTL_S
        ):
            return None
        try:
            comps = await meili_search_async(
                MEILISEARCH_INDEX_COMPETITIONS,
                {"q": "", "limit": 5000, "attributesToRetrieve": ["id", "poules"]},
            )
        except Exception:
            return None
        for comp in comps:
            cid = str(comp.get("id") or "").strip()
            if not cid:
                continue
            for p in comp.get("poules") or []:
                if isinstance(p, dict) and p.get("id"):
                    register_poule_competition(p["id"], cid, p.get("nom") or "")
        if comps:
            _POULE_COMP_INDEX_BUILT_AT = time.monotonic()
    hit = _POULE_TO_COMP_CACHE.get(pid)
    if hit:
        return hit
    # Phase 2/3 poules may not appear in ffbbserver_competitions yet; populate from rencontres index.
    await _get_rencontres_meta_index()
    return _POULE_TO_COMP_CACHE.get(pid)


def _format_salle_location(salle: Any) -> str:
    if not isinstance(salle, dict):
        return ""
    raw_carto = salle.get("cartographie")
    raw_commune = salle.get("commune")
    carto: dict[str, Any] = raw_carto if isinstance(raw_carto, dict) else {}
    commune: dict[str, Any] = raw_commune if isinstance(raw_commune, dict) else {}
    cp = str(carto.get("codePostal") or commune.get("codePostal") or "").strip()
    ville = str(carto.get("ville") or commune.get("libelle") or "").strip()
    cp_ville = f"{cp} {ville}".strip()
    parts = [
        str(salle.get("libelle") or salle.get("nom") or "").strip(),
        str(salle.get("adresse") or "").strip(),
        str(salle.get("adresseComplement") or "").strip(),
        cp_ville,
    ]
    return ", ".join(p for p in parts if p)


async def meili_search_async(index: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    base = (os.getenv("MEILISEARCH_URL") or MEILISEARCH_BASE_URL).rstrip("/")
    token = os.getenv(ENV_MEILISEARCH_TOKEN) or DEFAULT_FALLBACK_MEILISEARCH_TOKEN
    data = await http_post_json_async(
        f"{base}/indexes/{index}/search",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        body,
        cached_session=None,
    )
    hits = data.get("hits") if isinstance(data, dict) else None
    return hits if isinstance(hits, list) else []


LOCAL_ORGANISME_LOGO_FALLBACKS: dict[str, str] = {
    # SCABB Saint-Étienne Métropole (ARA0042091) — logo absent dans Meilisearch FFBB
    "200000002678778": "9f5523a8-e19d-50ab-92ab-6540fde505c1",
    "ARA0042091": "9f5523a8-e19d-50ab-92ab-6540fde505c1",
    # VILLEMONTAIS AS (ARA0042161) — blason officiel 1969, absent dans FFBB
    "11053": "687c11e6-5c16-51a9-8c7f-0f9718646aa3",
    "ARA0042161": "687c11e6-5c16-51a9-8c7f-0f9718646aa3",
    # CTC L'Ouest Roannais Basket (ORB) — logo absent dans FFBB
    "11023": "0b8e4448-7ae9-5407-8ff9-260df39a18e1",  # LENTIGNY US
    "ARA0042119": "0b8e4448-7ae9-5407-8ff9-260df39a18e1",
    "11046": "0b8e4448-7ae9-5407-8ff9-260df39a18e1",  # ST JEAN ST MAURICE LES LOUPS
    "ARA0042151": "0b8e4448-7ae9-5407-8ff9-260df39a18e1",
    # ST JEAN BONNEFONDS AVANT GARDE BASKET (ARA0042003) — logo absent dans FFBB
    "10937": "e1dfb5b4-18e5-51a0-ae33-aed6898bffcf",
    "ARA0042003": "e1dfb5b4-18e5-51a0-ae33-aed6898bffcf",
}


def resolve_organisme_logo_id(org: Any) -> str | None:
    """Extrait l'UUID de logo d'un organisme (dict ou modèle) ou applique le repli local data/logos."""
    if org is None:
        return None
    if isinstance(org, dict):
        raw_logo = org.get("logo")
        org_id = org.get("id")
        org_code = org.get("code")
    else:
        raw_logo = getattr(org, "logo", None)
        org_id = getattr(org, "id", None)
        org_code = getattr(org, "code", None)

    if isinstance(raw_logo, dict):
        logo_id = str(raw_logo.get("id") or "").strip()
        if logo_id:
            return logo_id
    elif isinstance(raw_logo, str) and raw_logo.strip():
        return raw_logo.strip()
    elif raw_logo is not None:
        raw_logo_id = getattr(raw_logo, "id", None)
        if isinstance(raw_logo_id, (str, int)):
            logo_id = str(raw_logo_id).strip()
            if logo_id:
                return logo_id

    for key in (org_id, org_code):
        if isinstance(key, (str, int)):
            k = str(key).strip()
            if k and k in LOCAL_ORGANISME_LOGO_FALLBACKS:
                return LOCAL_ORGANISME_LOGO_FALLBACKS[k]
    return None


async def organisme_from_meilisearch(
    organisme_id: int | str,
) -> dict[str, Any] | None:
    """Organisme et ses engagements, appariés sur `id` et `codeClub` exacts."""
    oid = str(organisme_id).strip()
    hits = await meili_search_async(
        MEILISEARCH_INDEX_ORGANISMES,
        {"q": f'"{oid}"', "attributesToSearchOn": ["id"], "limit": 5},
    )
    org = next((h for h in hits if str(h.get("id")) == oid), None)
    if org and not org.get("logo"):
        fallback_logo_id = resolve_organisme_logo_id(org)
        if fallback_logo_id:
            org = dict(org)
            org["logo"] = {"id": fallback_logo_id}
    code = org.get("code") if org else None
    if org and code:
        engagements = await meili_search_async(
            MEILISEARCH_INDEX_ENGAGEMENTS,
            {"q": f'"{code}"', "attributesToSearchOn": ["codeClub"], "limit": 1000},
        )
        matched_engs = [e for e in engagements if e.get("codeClub") == code]
        for e in matched_engs:
            p_obj = e.get("idPoule") or {}
            c_obj = e.get("idCompetition") or {}
            if isinstance(p_obj, dict) and isinstance(c_obj, dict):
                register_poule_competition(
                    p_obj.get("id") or "",
                    c_obj.get("id") or "",
                    p_obj.get("nom") or "",
                )
        org["engagements"] = matched_engs
    return org


async def competition_from_meilisearch(
    competition_id: int | str,
) -> dict[str, Any] | None:
    """Compétition reconstruite depuis l'index Meilisearch ffbbserver_competitions."""
    cid = str(competition_id).strip()
    if not cid:
        return None
    hits = await meili_search_async(
        MEILISEARCH_INDEX_COMPETITIONS,
        {"q": cid, "attributesToSearchOn": ["id"], "limit": 50},
    )
    comp = next((h for h in hits if str(h.get("id")) == cid), None)
    if not comp:
        return None
    for p in comp.get("poules") or []:
        if isinstance(p, dict) and p.get("id"):
            register_poule_competition(p["id"], cid, p.get("nom") or "")
    # Normaliser phases (liste de strings dans Meilisearch -> liste de dicts pour GetCompetitionResponse.from_dict)
    raw_phases = comp.get("phases")
    if isinstance(raw_phases, list) and any(
        not isinstance(ph, dict) for ph in raw_phases
    ):
        comp = dict(comp)
        comp["phases"] = []
    if isinstance(comp.get("saison"), dict):
        comp = dict(comp)
        comp["saison"] = comp["saison"].get("code") or str(
            comp["saison"].get("id") or ""
        )
    return comp


async def _resolve_sportsregions_salles(items: list[dict[str, Any]]) -> None:
    """Résout les liens ``/salle/salle-<id>`` SportsRegions via l'index Meilisearch des salles."""
    salle_ids = [
        str(m.get("_salle_id") or "")
        for m in items
        if m.get("_salle_id") and not m.get("salle")
    ]
    if not salle_ids:
        for m in items:
            m.pop("_salle_id", None)
        return
    try:
        index = await _get_salles_index()
    except Exception:
        index = {}
    for m in items:
        sid = str(m.pop("_salle_id", "") or "")
        if not sid or m.get("salle"):
            continue
        salle_doc = index.get(sid)
        if salle_doc:
            m["salle"] = dict(salle_doc)
            if not m.get("location"):
                m["location"] = _format_salle_location(salle_doc)


def _shared_token_count(a: str, b: str) -> int:
    return len(_significant_tokens(a) & _significant_tokens(b))


def _same_calendar_day(a: Any, b: Any) -> bool:
    day_a = str(a or "")[:10]
    day_b = str(b or "")[:10]
    return bool(day_a and day_b and day_a == day_b and day_a != "1970-01-01")


# Seuil de fusion : une date identique (0,5) + deux côtés reconnus (2 chacun) + au moins
# un côté fort (3) ⇒ 5,5. Un seul côté reconnu reste sous le seuil ; deux numéros
# d'équipe différents des DEUX côtés sont bloqués par `teams_numeric_conflict`.
_FIXTURE_MERGE_THRESHOLD = 5.0
_TEAM_KEYS = ("nomEquipe1", "nomEquipe2")


def _fixture_hour(item: dict[str, Any]) -> str:
    dt = str(item.get("date_rencontre") or "")
    return dt[11:16] if len(dt) >= 16 else ""


def _side_score(a: str, b: str) -> float:
    """Score de reconnaissance d'une équipe FFBB ↔ Score'n'co (0 si rien de commun)."""
    if teams_match(a, b):
        return 3.0
    shared = _shared_token_count(a, b)
    stem_hit = _token_stem_hit(a, b)
    if shared >= 2:
        return 3.0
    if shared == 1:
        return 2.5 if stem_hit else 2.0
    return 2.0 if stem_hit else 0.0


def _fixture_score(cand: dict[str, Any], inc: dict[str, Any]) -> float:
    """Similarité globale de deux rencontres : date, heure et les DEUX équipes.

    Corrige les faux négatifs de l'ancienne règle binaire (pluriels, sigles coupés,
    numérotation FFBB ≠ Score'n'co) tout en séparant les rencontres distinctes de la
    même journée : le seuil exige les deux côtés reconnus et refuse deux numéros
    d'équipe différents des deux côtés.
    """
    if not _same_calendar_day(cand.get("date_rencontre"), inc.get("date_rencontre")):
        return 0.0
    c1 = str(cand.get("nomEquipe1") or "")
    c2 = str(cand.get("nomEquipe2") or "")
    i1 = str(inc.get("nomEquipe1") or "")
    i2 = str(inc.get("nomEquipe2") or "")
    # Deux équipes distinctes du même club face aux mêmes adversaires : ne jamais fusionner
    # (perte silencieuse d'une rencontre). Un conflit d'un seul côté reste toléré (numérotation
    # FFBB ≠ Score'n'co sur une même équipe).
    if teams_numeric_conflict(c1, i1) and teams_numeric_conflict(c2, i2):
        return 0.0
    score = 0.5 + _side_score(c1, i1) + _side_score(c2, i2)
    hour_a, hour_b = _fixture_hour(cand), _fixture_hour(inc)
    if hour_a and hour_a == hour_b and hour_a != "00:00":
        score += 0.5
    reversed_score = 0.5 + _side_score(c1, i2) + _side_score(c2, i1)
    if reversed_score > score:
        return reversed_score - 0.5
    return score


def _is_scorenco(m: dict[str, Any]) -> bool:
    return str(m.get("id") or "").startswith("sc_")


def _record_team_aliases(
    aliases: dict[str, str] | None,
    sc_row: dict[str, Any],
    official_row: dict[str, Any],
) -> None:
    if aliases is None:
        return
    for k in ("nomEquipe1", "nomEquipe2"):
        sc_name = str(sc_row.get(k) or "")
        official = str(official_row.get(k) or "")
        if sc_name and official:
            aliases.setdefault(_norm_team(sc_name), official)


def _pair_with_engagements(
    rencontres: list[dict[str, Any]], engagement_names: list[str]
) -> dict[str, str]:
    """Associe chaque équipe Score'n'co à un engagement de la poule, un pour un.

    Une paire n'est retenue que si chacun est le seul candidat de l'autre ; elle libère
    ensuite les autres équipes (« Saint Amand » une fois « Saint Saulve » associé).
    La dernière équipe prend le dernier engagement, si tous les engagements sont nommés.
    """

    def _two_shared_words(a: str, b: str) -> bool:
        return _shared_token_count(a, b) >= 2 and not teams_numeric_conflict(a, b)

    teams = {str(m.get(k) or "") for m in rencontres for k in _TEAM_KEYS} - {""}
    free = {name for name in engagement_names if name}
    pairs: dict[str, str] = {}
    for matcher in (teams_match, _two_shared_words, teams_match_loose):
        found = True
        while found:
            found = False
            for team in sorted(teams):
                candidates = [name for name in free if matcher(name, team)]
                if len(candidates) != 1:
                    continue
                if sum(matcher(candidates[0], other) for other in teams) != 1:
                    continue
                pairs[team] = candidates[0]
                teams.discard(team)
                free.discard(candidates[0])
                found = True
    if len(teams) == len(free) == 1 and all(engagement_names):
        pairs[teams.pop()] = free.pop()
    return pairs


def _teams_without_engagement(
    pid: str, rencontres: list[dict[str, Any]], engagements: list[Any]
) -> list[dict[str, str]]:
    """Lignes de classement des équipes Score'n'co qu'aucun engagement n'a reconnues."""
    if not engagements or not all(_is_scorenco(m) for m in rencontres):
        return []
    known = set(_engagement_names(engagements))
    teams = {str(m.get(k) or "") for m in rencontres for k in _TEAM_KEYS} - {""}
    return [
        {"id": f"meili_{pid}_{idx}", "nom": name}
        for idx, name in enumerate(sorted(teams - known), start=1)
    ]


def _apply_team_aliases(
    rencontres: list[dict[str, Any]],
    aliases: dict[str, str],
    extra_official: list[str] | None = None,
) -> None:
    """Impose les noms FFBB aux rencontres Score'n'co (la FFBB fait foi).

    Chaque équipe Score'n'co est renommée via les appariements appris ou un nom
    officiel unique compatible ; une rencontre dont une équipe reste sans nom
    officiel est écartée, car elle peut doubler une rencontre officielle. Sans
    rencontre officielle, il n'y a pas de doublon possible : toutes sont gardées.
    """
    if all(_is_scorenco(m) for m in rencontres):
        names = _pair_with_engagements(rencontres, extra_official or [])
        for m in rencontres:
            for k in _TEAM_KEYS:
                m[k] = names.get(m[k], m[k])
        return
    official = {
        str(m.get(k) or "")
        for m in rencontres
        if not _is_scorenco(m)
        for k in ("nomEquipe1", "nomEquipe2")
        if m.get(k)
    }
    official.update(n for n in (extra_official or []) if n)
    if not official:
        return

    def _to_official(name: str) -> str | None:
        alias = aliases.get(_norm_team(name))
        if alias:
            return alias
        for matcher in (teams_match, teams_match_loose):
            cands = [o for o in official if matcher(o, name)]
            if cands:
                return cands[0] if len(cands) == 1 else None
        return None

    kept: list[dict[str, Any]] = []
    for m in rencontres:
        if _is_scorenco(m):
            n1 = _to_official(str(m.get("nomEquipe1") or ""))
            n2 = _to_official(str(m.get("nomEquipe2") or ""))
            if not n1 or not n2 or n1 == n2:
                continue
            m["nomEquipe1"], m["nomEquipe2"] = n1, n2
        kept.append(m)
    rencontres[:] = kept


def _engagement_names(engagements: list[Any]) -> list[str]:
    return [str(e.get("nom") or "") for e in engagements if isinstance(e, dict)]


def _official_only(rencontres: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rencontres archivables : jamais de ligne Score'n'co (source non officielle)."""
    return [m for m in rencontres if not _is_scorenco(m)]


def _copy_scorenco_team_ids(existing: dict[str, Any], inc: dict[str, Any]) -> None:
    """Reporte les ids d'équipe Score'n'co sur la rencontre conservée.

    La fusion tolère un domicile/extérieur inversé entre deux sources : les ids sont
    alors croisés pour rester attachés à la bonne équipe.
    """
    id1 = str(inc.get("idScorencoEquipe1") or "")
    id2 = str(inc.get("idScorencoEquipe2") or "")
    if not id1 and not id2:
        return
    e1, e2 = (
        str(existing.get("nomEquipe1") or ""),
        str(existing.get("nomEquipe2") or ""),
    )
    i1, i2 = str(inc.get("nomEquipe1") or ""), str(inc.get("nomEquipe2") or "")
    if _side_score(e1, i2) + _side_score(e2, i1) > _side_score(e1, i1) + _side_score(
        e2, i2
    ):
        id1, id2 = id2, id1
    if id1 and not existing.get("idScorencoEquipe1"):
        existing["idScorencoEquipe1"] = id1
    if id2 and not existing.get("idScorencoEquipe2"):
        existing["idScorencoEquipe2"] = id2


def relation_id(value: Any) -> str:
    """Id d'une relation FFBB, donnée seule (``"12"``) ou dépliée (``{"id": "12"}``)."""
    return str((value.get("id") if isinstance(value, dict) else value) or "").strip()


def _fill_engagement_ids(
    rencontres: list[dict[str, Any]], classements: list[dict[str, Any]]
) -> None:
    """Complète ``idEngagementEquipe1/2`` d'après le nom officiel de l'équipe.

    Un nom porté par deux engagements de la poule (deux équipes d'un club dont le
    numéro est omis) est ambigu : l'id reste vide.
    """
    ids_by_name: dict[str, set[str]] = {}
    named_ids = [
        (c["idEngagement"]["nom"], c["idEngagement"]["id"]) for c in classements
    ] + [
        (m.get(f"nomEquipe{side}"), m.get(f"idEngagementEquipe{side}"))
        for m in rencontres
        for side in (1, 2)
    ]
    for name, engagement_id in named_ids:
        if name and str(engagement_id or "").isdigit():
            ids_by_name.setdefault(_norm_team(name), set()).add(str(engagement_id))
    for m in rencontres:
        for side in (1, 2):
            if not m.get(f"idEngagementEquipe{side}"):
                ids = ids_by_name.get(_norm_team(m.get(f"nomEquipe{side}") or ""), ())
                m[f"idEngagementEquipe{side}"] = (
                    next(iter(ids)) if len(ids) == 1 else ""
                )


def _merge_poule_rencontres(
    rencontres: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    aliases: dict[str, str] | None = None,
) -> None:
    """Fusionne une source externe (Score'n'co, SportsRegions, Archive SQLite) sans écraser les données officielles.

    ``aliases`` collecte les correspondances nom Score'n'co -> nom officiel afin
    d'harmoniser ensuite les rencontres Score'n'co sans équivalent officiel.
    """
    if not incoming:
        return
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {
        (
            str(m.get("numeroJournee") or ""),
            _norm_team(m.get("nomEquipe1") or ""),
            _norm_team(m.get("nomEquipe2") or ""),
        ): m
        for m in rencontres
    }
    by_jour: dict[str, list[dict[str, Any]]] = {}
    for m in rencontres:
        by_jour.setdefault(str(m.get("numeroJournee") or ""), []).append(m)

    for inc in incoming:
        jour = str(inc.get("numeroJournee") or "")
        t1 = str(inc.get("nomEquipe1") or "")
        t2 = str(inc.get("nomEquipe2") or "")
        key = (jour, _norm_team(t1), _norm_team(t2))
        existing = by_key.get(key)
        if existing is None:
            for cand in by_jour.get(jour, ()):
                if teams_match(str(cand.get("nomEquipe1") or ""), t1) and teams_match(
                    str(cand.get("nomEquipe2") or ""), t2
                ):
                    existing = cand
                    break
        if existing is None:
            # Repli : même journée connue + même date + score de similarité des deux côtés.
            # On ne fusionne que si le meilleur candidat est nettemement devant (pas d'ambiguïté).
            pool = by_jour.get(jour) or [
                m
                for m in rencontres
                if _same_calendar_day(
                    m.get("date_rencontre"), inc.get("date_rencontre")
                )
            ]
            best: dict[str, Any] | None = None
            best_score = 0.0
            ambiguous = False
            for cand in pool:
                cand_score = _fixture_score(cand, inc)
                if cand_score < _FIXTURE_MERGE_THRESHOLD:
                    continue
                if cand_score > best_score + 0.25:
                    best, best_score, ambiguous = cand, cand_score, False
                elif cand is not best and abs(cand_score - best_score) <= 0.25:
                    ambiguous = True
            if best is not None and not ambiguous:
                existing = best
        if existing is None:
            rencontres.append(inc)
            by_key[key] = inc
            by_jour.setdefault(jour, []).append(inc)
            continue

        if _is_scorenco(inc) and not _is_scorenco(existing):
            _record_team_aliases(aliases, inc, existing)
        elif _is_scorenco(existing) and not _is_scorenco(inc):
            _record_team_aliases(aliases, existing, inc)

        if int(existing.get("joue") or 0) == 0 and int(inc.get("joue") or 0) == 1:
            existing["joue"] = 1
            existing["resultatEquipe1"] = str(inc.get("resultatEquipe1") or "")
            existing["resultatEquipe2"] = str(inc.get("resultatEquipe2") or "")

        ex_dt = str(existing.get("date_rencontre") or "")
        inc_dt = str(inc.get("date_rencontre") or "")
        ex_hhmm = ex_dt[11:16] if len(ex_dt) >= 16 else ""
        inc_hhmm = inc_dt[11:16] if len(inc_dt) >= 16 else ""
        if (
            inc_hhmm
            and inc_hhmm != "00:00"
            and (
                not ex_dt or ex_dt.startswith("1970-01-01") or ex_hhmm in ("", "00:00")
            )
        ):
            existing["date_rencontre"] = inc_dt
            if inc.get("horaire") or not existing.get("horaire"):
                existing["horaire"] = str(inc.get("horaire") or inc_hhmm)

        _copy_scorenco_team_ids(existing, inc)

        if not existing.get("salle") and inc.get("salle"):
            existing["salle"] = inc["salle"]
        if not existing.get("location") and inc.get("location"):
            existing["location"] = inc["location"]


def _engagement_team_name(engagement: dict[str, Any]) -> str:
    """Nom d'équipe tel que la FFBB l'écrit sur les rencontres (``CLUB - 2``)."""
    name = str(
        engagement.get("nomEquipe") or engagement.get("nomOrganisme") or ""
    ).strip()
    number = str(engagement.get("numeroEquipe") or "").strip()
    return f"{name} - {number}" if name and number else name


async def _poule_engagements_from_meilisearch(
    pid: str, competition_nom: str, poule_nom: str
) -> tuple[str, list[dict[str, str]]]:
    """``(competition_id, engagements)`` d'une poule absente de ffbbserver_competitions.

    L'index des engagements ne se filtre pas par id de poule : on filtre par noms,
    puis on ne garde que l'id exact (des poules de départements différents sont homonymes).
    """
    if not competition_nom or not poule_nom:
        return "", []
    try:
        hits = await meili_search_async(
            MEILISEARCH_INDEX_ENGAGEMENTS,
            {
                "q": "",
                "filter": (
                    f'idCompetition.nom = "{escape_meilisearch_value(competition_nom)}"'
                    f' AND idPoule.nom = "{escape_meilisearch_value(poule_nom)}"'
                ),
                "limit": 1000,
            },
        )
    except Exception as exc:
        logger.warning("Engagements de la poule indisponibles: %s", type(exc).__name__)
        return "", []

    cid = ""
    engagements: list[dict[str, str]] = []
    for hit in hits:
        if str((hit.get("idPoule") or {}).get("id") or "") != pid:
            continue
        cid = cid or str((hit.get("idCompetition") or {}).get("id") or "")
        engagements.append(
            {"id": str(hit.get("id") or ""), "nom": _engagement_team_name(hit)}
        )
    register_poule_competition(pid, cid, poule_nom)
    return cid, engagements


def _match_ranking_teams(engagements: list[str], teams: list[str]) -> dict[int, str]:
    """Associe chaque ligne du classement (par index) à une équipe des rencontres.

    Une équipe ne sert qu'une fois : « BC LYON » ne reprend pas les résultats de
    « BC LYON - 2 » quand cette équipe a sa propre ligne. Du plus sûr au moins sûr :
    même nom, même nom au numéro d'équipe près, puis nom inclus dans un seul autre.
    """
    names = {idx: _norm_team(name) for idx, name in enumerate(engagements) if name}
    free = {team: _norm_team(team) for team in sorted(teams)}
    matched: dict[int, str] = {}

    def _take(idx: int, team: str) -> None:
        matched[idx] = team
        del names[idx], free[team]

    def _without_number(name: str) -> str:
        return _TEAM_NUMBER_RE.sub("", name)

    for simplify in (str, _without_number):
        for idx, name in list(names.items()):
            for team, team_name in free.items():
                if simplify(name) == simplify(team_name):
                    _take(idx, team)
                    break
    for idx, name in list(names.items()):
        candidates = [t for t, n in free.items() if name in n or n in name]
        if len(candidates) == 1:
            _take(idx, candidates[0])
    return matched


async def poule_from_meilisearch(
    poule_id: int | str,
    competition_id: int | str | None = None,
) -> dict[str, Any] | None:
    """Reconstitue une poule (équipes engagées et rencontres) depuis Meilisearch."""
    pid = str(poule_id).strip()
    if not pid:
        return None

    cached_meta = _POULE_TO_COMP_CACHE.get(pid)
    if not cached_meta and not competition_id:
        cached_meta = await _ensure_poule_competition_cached(pid)
    cid = (
        str(competition_id).strip()
        if competition_id
        else (cached_meta[0] if cached_meta else "")
    )
    poule_nom = cached_meta[1] if cached_meta else ""

    comp_hit: dict[str, Any] | None = None
    poule_entry: dict[str, Any] | None = None

    if cid:
        comp_hit = await competition_from_meilisearch(cid)
        if comp_hit:
            for p in comp_hit.get("poules") or []:
                if isinstance(p, dict) and str(p.get("id")) == pid:
                    poule_entry = p
                    poule_nom = p.get("nom") or poule_nom
                    break

    engagements: list[Any] = (poule_entry or {}).get("engagements") or []
    rencontres: list[dict[str, Any]] = []
    if not cid and not poule_entry:
        sc_only, sr_only = await asyncio.gather(
            fetch_scorenco_poule_rencontres(pid),
            fetch_sportsregions_poule_rencontres(pid),
        )
        await _resolve_sportsregions_salles(sr_only)
        archived_only = _official_only(load_archived_rencontres(pid))
        if not sc_only and not sr_only and not archived_only:
            return None
        aliases: dict[str, str] = {}
        _merge_poule_rencontres(rencontres, sr_only, aliases)
        _merge_poule_rencontres(rencontres, archived_only, aliases)
        _merge_poule_rencontres(rencontres, sc_only, aliases)
        cid, engagements = await _poule_engagements_from_meilisearch(
            pid, *scorenco_poule_names(pid)
        )
        _apply_team_aliases(rencontres, aliases, _engagement_names(engagements))
        if sr_only:
            archive_rencontres(pid, _official_only(rencontres))
    else:
        rencontres_raw: list[dict[str, Any]] = []
        if cid and poule_nom:
            safe_nom = poule_nom.replace('"', '\\"')
            rencontres_raw = await meili_search_async(
                MEILISEARCH_INDEX_RENCONTRES,
                {
                    "q": "",
                    "filter": f'competitionId.id = "{cid}" AND idPoule.nom = "{safe_nom}"',
                    "limit": 500,
                },
            )
        elif cid:
            all_comp_r = await meili_search_async(
                MEILISEARCH_INDEX_RENCONTRES,
                {
                    "q": "",
                    "filter": f'competitionId.id = "{cid}"',
                    "limit": 500,
                },
            )
            rencontres_raw = [
                r for r in all_comp_r if str((r.get("idPoule") or {}).get("id")) == pid
            ]

        for r in rencontres_raw:
            if not isinstance(r, dict):
                continue
            p_obj = r.get("idPoule") or {}
            p_id = str(p_obj.get("id") if isinstance(p_obj, dict) else p_obj or "")
            if p_id and p_id != pid:
                continue
            if not poule_nom and isinstance(p_obj, dict) and p_obj.get("nom"):
                poule_nom = str(p_obj.get("nom"))

            org1 = r.get("idOrganismeEquipe1") or {}
            org2 = r.get("idOrganismeEquipe2") or {}
            logo1 = resolve_organisme_logo_id(org1) or ""
            logo2 = resolve_organisme_logo_id(org2) or ""

            dt_r = str(r.get("date_rencontre") or r.get("date") or "1970-01-01")
            horaire = ""
            if "T" in dt_r and len(dt_r) >= 16 and dt_r[11:16] != "00:00":
                horaire = dt_r[11:16]
            salle_obj = r.get("salle") if isinstance(r.get("salle"), dict) else None
            location_str = _format_salle_location(salle_obj)

            rencontres.append(
                {
                    "id": str(r.get("id") or ""),
                    "numero": str(r.get("numero") or ""),
                    "numeroJournee": str(r.get("numeroJournee") or ""),
                    "idPoule": pid,
                    "competitionId": cid,
                    "resultatEquipe1": str(r.get("resultatEquipe1") or ""),
                    "resultatEquipe2": str(r.get("resultatEquipe2") or ""),
                    "joue": 1 if r.get("joue") in (True, 1, "1") else 0,
                    "nomEquipe1": str(r.get("nomEquipe1") or ""),
                    "nomEquipe2": str(r.get("nomEquipe2") or ""),
                    "idOrganismeEquipe1": (
                        str(org1.get("id") or "") if isinstance(org1, dict) else ""
                    ),
                    "idOrganismeEquipe2": (
                        str(org2.get("id") or "") if isinstance(org2, dict) else ""
                    ),
                    "idEngagementEquipe1": relation_id(r.get("idEngagementEquipe1")),
                    "idEngagementEquipe2": relation_id(r.get("idEngagementEquipe2")),
                    "logoEquipe1": str(logo1 or ""),
                    "logoEquipe2": str(logo2 or ""),
                    "date_rencontre": dt_r,
                    "horaire": horaire,
                    "salle": salle_obj,
                    "location": location_str,
                }
            )

        # Enrichissement Score'n'co (horaires confirmés et lieux France entière) + SportsRegions + Archive SQLite
        sc_rencontres, sr_rencontres = await asyncio.gather(
            fetch_scorenco_poule_rencontres(pid, cid),
            fetch_sportsregions_poule_rencontres(pid, cid),
        )
        await _resolve_sportsregions_salles(sr_rencontres)
        archived_rencontres = _official_only(load_archived_rencontres(pid, cid))
        team_aliases: dict[str, str] = {}
        _merge_poule_rencontres(rencontres, sr_rencontres, team_aliases)
        _merge_poule_rencontres(rencontres, archived_rencontres, team_aliases)
        _merge_poule_rencontres(rencontres, sc_rencontres, team_aliases)
        if not engagements:
            comp_nom, sc_poule_nom = scorenco_poule_names(pid)
            for r in rencontres_raw:
                comp = r.get("competitionId") if isinstance(r, dict) else None
                if isinstance(comp, dict) and comp.get("nom"):
                    comp_nom = str(comp["nom"])
                    break
            _, engagements = await _poule_engagements_from_meilisearch(
                pid, comp_nom, poule_nom or sc_poule_nom
            )
        _apply_team_aliases(rencontres, team_aliases, _engagement_names(engagements))

        official_rows = _official_only(rencontres)
        if official_rows:
            archive_rencontres(pid, official_rows)

    rencontres.sort(
        key=lambda m: (
            (
                int(m["numeroJournee"])
                if str(m.get("numeroJournee") or "").isdigit()
                else 999
            ),
            str(m.get("date_rencontre") or ""),
        )
    )

    classements: list[dict[str, Any]] = []
    engagements = [
        *engagements,
        *_teams_without_engagement(pid, rencontres, engagements),
    ]
    for idx, eng in enumerate(engagements, start=1):
        if not isinstance(eng, dict):
            continue
        classements.append(
            {
                "id": f"{pid}_{idx}",
                "position": idx,
                "idEngagement": {
                    "id": str(eng.get("id") or ""),
                    "nom": str(eng.get("nom") or ""),
                },
                "organisme": {
                    "id": "",
                    "nom": str(eng.get("nom") or ""),
                },
                "idCompetition": cid,
                "idPoule": {"id": pid},
                "points": 0,
                "matchJoues": 0,
                "gagnes": 0,
                "perdus": 0,
                "paniersMarques": 0,
                "paniersEncaisses": 0,
                "difference": 0,
                "quotient": 0.0,
            }
        )

    _fill_engagement_ids(rencontres, classements)

    # Calculer les statistiques réelles depuis les rencontres jouées de la poule
    teams_stats: dict[str, dict[str, Any]] = {}
    for r in rencontres:
        for k in ["nomEquipe1", "nomEquipe2"]:
            name = r.get(k)
            if name and name not in teams_stats:
                teams_stats[name] = {
                    "nom": name,
                    "matchJoues": 0,
                    "gagnes": 0,
                    "perdus": 0,
                    "points": 0,
                    "paniersMarques": 0,
                    "paniersEncaisses": 0,
                }
        if r.get("joue") == 1:
            try:
                s1 = int(r.get("resultatEquipe1", 0) or 0)
                s2 = int(r.get("resultatEquipe2", 0) or 0)
                t1 = r.get("nomEquipe1")
                t2 = r.get("nomEquipe2")
                if t1 and t2 and (s1 > 0 or s2 > 0):
                    teams_stats[t1]["matchJoues"] += 1
                    teams_stats[t2]["matchJoues"] += 1
                    teams_stats[t1]["paniersMarques"] += s1
                    teams_stats[t1]["paniersEncaisses"] += s2
                    teams_stats[t2]["paniersMarques"] += s2
                    teams_stats[t2]["paniersEncaisses"] += s1
                    if s1 > s2:
                        teams_stats[t1]["gagnes"] += 1
                        teams_stats[t1]["points"] += 2
                        teams_stats[t2]["perdus"] += 1
                        teams_stats[t2]["points"] += 1
                    elif s2 > s1:
                        teams_stats[t2]["gagnes"] += 1
                        teams_stats[t2]["points"] += 2
                        teams_stats[t1]["perdus"] += 1
                        teams_stats[t1]["points"] += 1
            except (ValueError, TypeError):
                # Scores illisibles (données Meilisearch partielles) : la
                # rencontre est exclue du calcul du classement.
                pass

    if classements and teams_stats:
        ranked_teams = _match_ranking_teams(
            [c["organisme"]["nom"] for c in classements], list(teams_stats)
        )
        for idx, c in enumerate(classements):
            if idx in ranked_teams:
                st = teams_stats[ranked_teams[idx]]
                diff = st["paniersMarques"] - st["paniersEncaisses"]
                quot = (
                    round(st["paniersMarques"] / st["paniersEncaisses"], 3)
                    if st["paniersEncaisses"] > 0
                    else 0.0
                )
                c.update(
                    {
                        "points": st["points"],
                        "matchJoues": st["matchJoues"],
                        "gagnes": st["gagnes"],
                        "perdus": st["perdus"],
                        "paniersMarques": st["paniersMarques"],
                        "paniersEncaisses": st["paniersEncaisses"],
                        "difference": diff,
                        "quotient": quot,
                    }
                )
        classements.sort(
            key=lambda x: (
                int(x.get("points") or 0),
                int(x.get("difference") or 0),
                int(x.get("paniersMarques") or 0),
            ),
            reverse=True,
        )
        for idx, c in enumerate(classements, start=1):
            c["position"] = idx

    # Si le tableau de bord n'a pas pu récupérer les engagements officiels depuis la compétition,
    # on déduit les équipes et classements directement depuis les rencontres de la poule.
    if not classements and rencontres:
        sorted_teams = sorted(
            teams_stats.values(),
            key=lambda x: (x["points"], x["paniersMarques"] - x["paniersEncaisses"]),
            reverse=True,
        )
        for idx, t in enumerate(sorted_teams, start=1):
            diff = t["paniersMarques"] - t["paniersEncaisses"]
            quot = (
                round(t["paniersMarques"] / t["paniersEncaisses"], 3)
                if t["paniersEncaisses"] > 0
                else 0.0
            )
            classements.append(
                {
                    "id": f"{pid}_{idx}",
                    "position": idx,
                    "idEngagement": {
                        "id": f"meili_{pid}_{idx}",
                        "nom": t["nom"],
                    },
                    "organisme": {
                        "id": "",
                        "nom": t["nom"],
                    },
                    "idCompetition": cid,
                    "idPoule": {"id": pid},
                    "points": t["points"],
                    "matchJoues": t["matchJoues"],
                    "gagnes": t["gagnes"],
                    "perdus": t["perdus"],
                    "paniersMarques": t["paniersMarques"],
                    "paniersEncaisses": t["paniersEncaisses"],
                    "difference": diff,
                    "quotient": quot,
                }
            )

    poule: dict[str, Any] = {
        "id": pid,
        "nom": poule_nom or f"Poule {pid}",
        "rencontres": rencontres,
        "classements": classements,
    }
    if scorenco_poule_incomplete(pid):
        # Des rencontres peuvent manquer, et le classement est calculé sur elles.
        poule["degraded"] = True
    return poule


async def club_rencontres_from_meilisearch(club_code: str) -> list[dict[str, Any]]:
    """Rencontres du club. L'index ne couvre qu'une fenêtre glissante (~2 semaines)."""
    if not club_code.isalnum():
        return []
    return await meili_search_async(
        MEILISEARCH_INDEX_RENCONTRES,
        {
            "q": "",
            "filter": (
                f'idOrganismeEquipe1.code = "{club_code}" OR idOrganismeEquipe2.code = "{club_code}"'
            ),
            "limit": 1000,
        },
    )


# maxTotalHits Meilisearch = 5000 : on découpe ffbbserver_salles (~8020 docs) en 4 tranches.
_SALLES_PARTITIONS = (
    "_geo.lat >= 48",
    "_geo.lat >= 46 AND _geo.lat < 48",
    "_geo.lat < 46",
    "_geo.lat NOT EXISTS",
)
_SALLES_FIELDS = [
    "id",
    "numero",
    "libelle",
    "libelle2",
    "adresse",
    "adresseComplement",
    "capaciteSpectateur",
    "telephone",
    "mail",
    "type",
    "cartographie",
    "commune",
    "_geo",
    "thumbnail",
]
_SALLES_TTL_S = 24 * 3600.0
_SALLES_BY_ID: dict[str, dict[str, Any]] = {}
_SALLES_BUILT_AT = 0.0
_SALLES_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _get_salles_lock() -> asyncio.Lock:
    global _SALLES_LOCK
    loop = asyncio.get_running_loop()
    if _SALLES_LOCK is None or _SALLES_LOCK[0] is not loop:
        _SALLES_LOCK = (loop, asyncio.Lock())
    return _SALLES_LOCK[1]


def clear_salles_cache() -> None:
    """Vide le cache mémoire de l'index des salles (utile pour les tests)."""
    global _SALLES_BY_ID, _SALLES_BUILT_AT
    _SALLES_BY_ID = {}
    _SALLES_BUILT_AT = 0.0


async def _get_salles_index() -> dict[str, dict[str, Any]]:
    global _SALLES_BY_ID, _SALLES_BUILT_AT
    now = time.monotonic()
    if _SALLES_BY_ID and (now - _SALLES_BUILT_AT) < _SALLES_TTL_S:
        return _SALLES_BY_ID

    async with _get_salles_lock():
        now = time.monotonic()
        if _SALLES_BY_ID and (now - _SALLES_BUILT_AT) < _SALLES_TTL_S:
            return _SALLES_BY_ID
        batches = await asyncio.gather(
            *(
                meili_search_async(
                    MEILISEARCH_INDEX_SALLES,
                    {
                        "q": "",
                        "filter": flt,
                        "limit": 5000,
                        "attributesToRetrieve": _SALLES_FIELDS,
                    },
                )
                for flt in _SALLES_PARTITIONS
            )
        )
        by_id: dict[str, dict[str, Any]] = {}
        for hits in batches:
            for doc in hits:
                sid = str(doc.get("id") or "").strip()
                if sid:
                    by_id[sid] = doc
        if by_id:
            _SALLES_BY_ID = by_id
            _SALLES_BUILT_AT = time.monotonic()
    return _SALLES_BY_ID


async def salle_from_meilisearch(salle_id: int | str) -> dict[str, Any] | None:
    """Résout une salle par ID depuis l'index Meilisearch ffbbserver_salles (sans Directus)."""
    sid = str(salle_id).strip()
    if not sid:
        return None
    index = await _get_salles_index()
    hit = index.get(sid)
    return dict(hit) if hit is not None else None


# maxTotalHits Meilisearch = 5000 : découpe ffbbserver_rencontres (~34k docs) en tranches bornées.
_RENCONTRES_PARTITIONS = (
    'niveau = "Régional" AND joue = true',
    'niveau = "Régional" AND joue = false',
    'niveau NOT IN ["Départemental", "Régional"]',
    'niveau = "Départemental" AND joue = true AND competitionId.sexe != "Masculin"',
    (
        'niveau = "Départemental" AND joue = true AND competitionId.sexe = "Masculin" '
        'AND competitionId.categorie.code IN ["SE", "U18", "U21", "VE"]'
    ),
    (
        'niveau = "Départemental" AND joue = true AND competitionId.sexe = "Masculin" '
        'AND competitionId.categorie.code NOT IN ["SE", "U18", "U21", "VE"]'
    ),
    (
        'niveau = "Départemental" AND joue = false AND competitionId.sexe != "Masculin" '
        'AND competitionId.categorie.code IN ["SE", "U18", "U21", "VE"]'
    ),
    (
        'niveau = "Départemental" AND joue = false AND competitionId.sexe != "Masculin" '
        'AND competitionId.categorie.code NOT IN ["SE", "U18", "U21", "VE"]'
    ),
    (
        'niveau = "Départemental" AND joue = false AND competitionId.sexe = "Masculin" '
        'AND competitionId.categorie.code IN ["SE", "U18", "U21", "VE"]'
    ),
    (
        'niveau = "Départemental" AND joue = false AND competitionId.sexe = "Masculin" '
        'AND competitionId.categorie.code IN ["U13", "U15", "U17"]'
    ),
    (
        'niveau = "Départemental" AND joue = false AND competitionId.sexe = "Masculin" '
        'AND competitionId.categorie.code NOT IN ["SE", "U18", "U21", "VE", "U13", "U15", "U17"]'
    ),
)
_RENCONTRES_TTL_S = 900.0
_RENCONTRES_META_BY_ID: dict[str, tuple[str, Any]] = {}
_RENCONTRES_BUILT_AT = 0.0
_RENCONTRES_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _get_rencontres_lock() -> asyncio.Lock:
    global _RENCONTRES_LOCK
    loop = asyncio.get_running_loop()
    if _RENCONTRES_LOCK is None or _RENCONTRES_LOCK[0] is not loop:
        _RENCONTRES_LOCK = (loop, asyncio.Lock())
    return _RENCONTRES_LOCK[1]


def clear_rencontres_cache() -> None:
    """Vide le cache mémoire de l'index des rencontres (utile pour les tests)."""
    global _RENCONTRES_META_BY_ID, _RENCONTRES_BUILT_AT
    _RENCONTRES_META_BY_ID = {}
    _RENCONTRES_BUILT_AT = 0.0


async def _get_rencontres_meta_index() -> dict[str, tuple[str, Any]]:
    global _RENCONTRES_META_BY_ID, _RENCONTRES_BUILT_AT
    now = time.monotonic()
    if _RENCONTRES_META_BY_ID and (now - _RENCONTRES_BUILT_AT) < _RENCONTRES_TTL_S:
        return _RENCONTRES_META_BY_ID

    async with _get_rencontres_lock():
        now = time.monotonic()
        if _RENCONTRES_META_BY_ID and (now - _RENCONTRES_BUILT_AT) < _RENCONTRES_TTL_S:
            return _RENCONTRES_META_BY_ID
        batches = await asyncio.gather(
            *(
                meili_search_async(
                    MEILISEARCH_INDEX_RENCONTRES,
                    {
                        "q": "",
                        "filter": flt,
                        "limit": 5000,
                        "attributesToRetrieve": [
                            "id",
                            "competitionId.id",
                            "date_rencontre_timestamp",
                            "idPoule",
                        ],
                    },
                )
                for flt in _RENCONTRES_PARTITIONS
            )
        )
        by_id: dict[str, tuple[str, Any]] = {}
        for hits in batches:
            for doc in hits:
                rid = str(doc.get("id") or "").strip()
                if not rid:
                    continue
                comp_obj = doc.get("competitionId")
                cid = (
                    str(comp_obj.get("id") or "").strip()
                    if isinstance(comp_obj, dict)
                    else str(comp_obj or "").strip()
                )
                by_id[rid] = (cid, doc.get("date_rencontre_timestamp"))
                p_obj = doc.get("idPoule")
                if isinstance(p_obj, dict) and p_obj.get("id") and cid:
                    pid_str = str(p_obj["id"]).strip()
                    if pid_str not in _POULE_TO_COMP_CACHE:
                        register_poule_competition(
                            pid_str, cid, str(p_obj.get("nom") or "")
                        )
        if by_id:
            _RENCONTRES_META_BY_ID = by_id
            _RENCONTRES_BUILT_AT = time.monotonic()
    return _RENCONTRES_META_BY_ID


def _normalize_rencontre_hit(hit: dict[str, Any]) -> dict[str, Any]:
    out = dict(hit)
    out["id"] = str(out.get("id") or "")
    out["joue"] = 1 if out.get("joue") in (True, 1, "1") else 0
    if not out.get("horaire"):
        dt_r = str(out.get("date_rencontre") or "")
        if "T" in dt_r and len(dt_r) >= 16:
            hhmm = dt_r[11:16]
            if hhmm != "00:00":
                out["horaire"] = hhmm
    gs = out.get("gsId")
    if isinstance(gs, dict) and "stats_full" in gs:
        out["gsId"] = {k: v for k, v in gs.items() if k != "stats_full"}
    return out


async def rencontre_from_meilisearch(
    rencontre_id: int | str,
) -> dict[str, Any] | None:
    """Résout une rencontre par ID depuis Meilisearch ffbbserver_rencontres ou l'archive SQLite."""
    rid = str(rencontre_id).strip()
    if not rid:
        return None

    archived = load_archived_rencontre_by_id(rid)
    if archived is not None:
        return dict(archived)

    index = await _get_rencontres_meta_index()
    meta = index.get(rid)
    if meta is not None:
        cid, ts = meta
        filters: list[str] = []
        if cid:
            safe_cid = escape_meilisearch_value(cid)
            filters.append(f'competitionId.id = "{safe_cid}"')
        if ts is not None:
            filters.append(f"date_rencontre_timestamp = {int(ts)}")
        if filters:
            hits = await meili_search_async(
                MEILISEARCH_INDEX_RENCONTRES,
                {"q": "", "filter": " AND ".join(filters), "limit": 500},
            )
            match = next(
                (h for h in hits if str(h.get("id") or "").strip() == rid), None
            )
            if match is not None:
                return _normalize_rencontre_hit(match)

    return None


async def lives_from_meilisearch() -> list[dict[str, Any]]:
    """Retourne les rencontres LiveStats actives ou programmées aujourd'hui depuis Meilisearch."""
    hits = await meili_search_async(
        MEILISEARCH_INDEX_RENCONTRES,
        {"q": "", "filter": "gsId.matchStatus EXISTS", "limit": 500},
    )
    today_paris = datetime.now(ZoneInfo("Europe/Paris")).date().isoformat()
    lives: list[dict[str, Any]] = []
    for hit in hits:
        gs = hit.get("gsId")
        if not isinstance(gs, dict):
            continue
        current_status = str(gs.get("currentStatus") or "").strip().lower()
        match_status = str(gs.get("matchStatus") or "").strip().lower()
        match_time = str(gs.get("matchTime") or hit.get("date_rencontre") or "")
        is_active = bool(gs.get("socket_opened")) or (
            bool(current_status)
            and current_status
            not in ("complete", "completed", "cancelled", "postponed")
            and match_status not in ("complet et terminé", "reporté", "abandonné")
        )
        is_today = match_time[:10] == today_paris and match_status not in (
            "reporté",
            "abandonné",
        )
        if not (is_active or is_today):
            continue
        lives.append({k: v for k, v in gs.items() if k != "stats_full"})
    lives.sort(
        key=lambda g: (str(g.get("matchTime") or ""), str(g.get("matchId") or ""))
    )
    return lives
