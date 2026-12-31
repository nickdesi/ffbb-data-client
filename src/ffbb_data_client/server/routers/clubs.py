"""Clubs, teams, and matches router."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi import Path as PathParam

from ...exceptions import FFBBRateLimitError
from ...helpers.meilisearch_fallback import (
    club_rencontres_from_meilisearch as _club_rencontres_from_meilisearch,
)
from ...helpers.meilisearch_fallback import (
    discover_sportsregions_club_phase_teams as _discover_sportsregions_club_phase_teams,
)
from ...helpers.meilisearch_fallback import (
    fetch_sportsregions_poule_rencontres as _fetch_sportsregions_poule_rencontres,
)
from ...helpers.meilisearch_fallback import (
    organisme_from_meilisearch as _organisme_from_meilisearch,
)
from ...helpers.meilisearch_fallback import (
    relation_id,
    resolve_organisme_logo_id,
)
from ...helpers.normalization import parse_categorie
from ...helpers.poule_archive import (
    load_archived_rencontres as _load_archived_rencontres,
)
from ...helpers.scorenco_fallback import (
    extract_poule_id_from_fede_url,
    scorenco_club_incomplete,
    scorenco_club_window,
    scorenco_place_to_salle,
    scorenco_time_to_paris,
    teams_match,
    teams_match_loose,
)
from ...helpers.scorenco_fallback import (
    fetch_scorenco_club_events as _fetch_scorenco_club_events,
)
from ...utils.rate_limiter import get_directus_rate_limiter
from ...utils.retry_utils import waf_blocked_hosts
from ...utils.secure_logging import get_secure_logger
from ..cache import (
    DEGRADED_CACHE_CONTROL,
    NOT_FOUND_CACHE_CONTROL,
    TEAMS_CACHE_CONTROL,
    _club_teams_cache,
    _internal_error,
    _logo_cache,
    _rate_limit_error,
    _salle_cache,
    get_cached_organisme,
    get_cached_organisme_async,
    match_aware_cache_control,
)
from ..compat import api_attr
from ..pipeline import DataSourcePipeline

logger = get_secure_logger("ffbb_data_client.api")
router = APIRouter()


def get_client() -> Any:
    from ..compat import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


async def organisme_from_meilisearch(organisme_id: int | str) -> Any:
    return await api_attr("organisme_from_meilisearch", _organisme_from_meilisearch)(
        organisme_id
    )


async def club_rencontres_from_meilisearch(club_code: str) -> Any:
    return await api_attr(
        "club_rencontres_from_meilisearch", _club_rencontres_from_meilisearch
    )(club_code)


async def fetch_scorenco_club_events(*args: Any, **kwargs: Any) -> Any:
    return await api_attr("fetch_scorenco_club_events", _fetch_scorenco_club_events)(
        *args, **kwargs
    )


async def fetch_sportsregions_poule_rencontres(*args: Any, **kwargs: Any) -> Any:
    return await api_attr(
        "fetch_sportsregions_poule_rencontres", _fetch_sportsregions_poule_rencontres
    )(*args, **kwargs)


async def discover_sportsregions_club_phase_teams(*args: Any, **kwargs: Any) -> Any:
    return await api_attr(
        "discover_sportsregions_club_phase_teams",
        _discover_sportsregions_club_phase_teams,
    )(*args, **kwargs)


def load_archived_rencontres(*args: Any, **kwargs: Any) -> Any:
    return api_attr("load_archived_rencontres", _load_archived_rencontres)(
        *args, **kwargs
    )


WEEKDAYS_FR = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MONTHS_FR = [
    "Janvier",
    "Février",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Août",
    "Septembre",
    "Octobre",
    "Novembre",
    "Décembre",
]


def format_french_date(iso_str: str) -> str:
    """Formats 'YYYY-MM-DD' into French readable string 'Samedi 12 Décembre 2026'."""
    if not iso_str:
        return ""
    try:
        parts = iso_str.split("-")
        if len(parts) != 3:
            return iso_str
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        dt = datetime(y, m, d)
        weekday = WEEKDAYS_FR[dt.weekday()]
        return f"{weekday} {d} {MONTHS_FR[m - 1]} {y}"
    except Exception:
        return iso_str


def normalize_team_name(
    team_raw: str, comp_name: str = "", eng_numero_equipe: str | int | None = None
) -> str:
    """Normalise le nom d'une équipe en réutilisant le parser centralisé parse_categorie."""
    raw = (team_raw or "").strip()
    comp = (comp_name or "").strip()
    combined = f"{raw} {comp}".strip()

    parsed = parse_categorie(combined)
    cat = parsed.categorie or "SENIOR"
    gender = parsed.sexe or "M"

    if "MIXTE" in combined.upper() or "MIXED" in combined.upper():
        gender = "MIXTE"

    # Priorité au numéro d'équipe explicitement présent dans le nom brut (ex: "STADE CLERMONTOIS - 2")
    # ou dans l'engagement FFBB (eng.numeroEquipe). Pour les jeunes, ne jamais prendre "Division 2" / "Phase 2"
    # du libellé de compétition comme numéro d'équipe.
    m_num = re.search(r"[- ](\d+)$", raw)
    eng_num_str = (
        str(eng_numero_equipe).strip()
        if eng_numero_equipe is not None and str(eng_numero_equipe).strip().isdigit()
        else ""
    )
    if m_num:
        num = m_num.group(1)
    elif eng_num_str:
        num = eng_num_str
    elif cat.startswith("U"):
        parsed_raw = parse_categorie(raw)
        num = str(parsed_raw.numero_equipe) if parsed_raw.numero_equipe else "1"
    else:
        num = str(parsed.numero_equipe) if parsed.numero_equipe else "1"

    if cat.startswith("U"):
        if gender == "MIXTE":
            return f"{cat} MIXTE" if num == "1" else f"{cat} MIXTE {num}"
        return f"{cat} {gender}{num}"

    return f"{cat} {gender}{num}"


def clean_opponent_name(opp_raw: str) -> str:
    if not opp_raw:
        return "Adversaire Inconnu"
    cleaned = opp_raw.strip()
    cleaned = re.sub(r"^(IE\s*[-]?\s*|CTC\s*[-]?\s*)", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def resolve_exact_salle_address(
    client, salle_id: Any = None, org_id: Any = None, default_name: str = ""
) -> str:
    """Résout l'adresse complète et exacte du gymnase via l'API FFBB (Nom, Rue, CP Ville) de façon synchrone."""
    s_id_clean = (
        str(getattr(salle_id, "id", None) or salle_id or "").strip() if salle_id else ""
    )
    org_id_clean = str(org_id or "").strip() if org_id else ""

    # Mutualisation de cache : recherche par salle directe, par organisme, ou par clé composite
    if s_id_clean and f"salle_{s_id_clean}" in _salle_cache:
        return str(_salle_cache[f"salle_{s_id_clean}"])
    if not s_id_clean and org_id_clean and f"org_{org_id_clean}" in _salle_cache:
        return str(_salle_cache[f"org_{org_id_clean}"])
    cache_key = f"{s_id_clean}_{org_id_clean}"
    if cache_key in _salle_cache:
        return str(_salle_cache[cache_key])

    nom = ""
    adresse = ""
    cp = ""
    ville = ""

    if salle_id:
        try:
            s_id = getattr(salle_id, "id", None) or salle_id
            salle = client.get_salle(str(s_id))
            if salle:
                nom = getattr(salle, "libelle", "") or getattr(salle, "nom", "") or ""
                adresse = getattr(salle, "adresse", "") or ""
                cp = getattr(salle, "codePostal", "") or getattr(salle, "cp", "") or ""
                ville = getattr(salle, "ville", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération des détails de la salle")

    if salle_id and (not cp or not ville):
        try:
            s_id_str = str(getattr(salle_id, "id", None) or salle_id)
            queries = [adresse] if adresse else []
            if nom:
                queries.append(nom)
            for q in queries:
                res = client.search_salles(q)
                if res and getattr(res, "hits", None):
                    for h in res.hits:
                        carto_id = getattr(
                            getattr(h, "cartographie", None), "cartographie_id", ""
                        )
                        if (
                            carto_id == f"S-{s_id_str}"
                            or str(getattr(h, "id", "")) == s_id_str
                        ):
                            c = getattr(h, "commune", None)
                            if c:
                                cp = (
                                    getattr(c, "code_postal", "")
                                    or getattr(c, "codePostal", "")
                                    or ""
                                )
                                ville = getattr(c, "libelle", "") or ""
                            break
                if cp and ville:
                    break
        except Exception:
            logger.debug("Erreur lors de la recherche complémentaire de la salle")

    if org_id and (not cp or not ville or not nom or not adresse):
        try:
            org = get_cached_organisme(client, org_id)
            if org:
                o_salle = getattr(org, "salle", None)
                if o_salle:
                    if not nom:
                        nom = (
                            getattr(o_salle, "libelle", "")
                            or getattr(o_salle, "nom", "")
                            or ""
                        )
                    if not adresse:
                        adresse = getattr(o_salle, "adresse", "") or ""
                    c = getattr(o_salle, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""

                if not cp or not ville:
                    c = getattr(org, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération de la salle organisme")

    cp_ville = f"{cp} {ville}".strip()
    parts = [p for p in [nom, adresse, cp_ville] if p]
    if parts:
        res = ", ".join(parts)
        _salle_cache[cache_key] = res
        if s_id_clean:
            _salle_cache[f"salle_{s_id_clean}"] = res
        if org_id_clean and not s_id_clean:
            _salle_cache[f"org_{org_id_clean}"] = res
        return res

    return default_name or "Lieu à confirmer"


_salle_inflight: dict[tuple[int, int, str], asyncio.Task[str]] = {}


async def resolve_exact_salle_address_async(
    client, salle_id: Any = None, org_id: Any = None, default_name: str = ""
) -> str:
    """Résout l'adresse complète et exacte du gymnase de façon asynchrone non-bloquante."""
    s_id_clean = (
        str(getattr(salle_id, "id", None) or salle_id or "").strip() if salle_id else ""
    )
    org_id_clean = str(org_id or "").strip() if org_id else ""

    # Mutualisation de cache : recherche par salle directe, par organisme, ou par clé composite
    if s_id_clean and f"salle_{s_id_clean}" in _salle_cache:
        return str(_salle_cache[f"salle_{s_id_clean}"])
    if not s_id_clean and org_id_clean and f"org_{org_id_clean}" in _salle_cache:
        return str(_salle_cache[f"org_{org_id_clean}"])
    cache_key = f"{s_id_clean}_{org_id_clean}"
    if cache_key in _salle_cache:
        return str(_salle_cache[cache_key])

    inflight_key = (id(asyncio.get_running_loop()), id(client), cache_key)
    existing = _salle_inflight.get(inflight_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _resolve() -> str:
        from ...helpers.meilisearch_fallback import salle_from_meilisearch
        from ...utils.rate_limiter import get_directus_rate_limiter

        nom = ""
        adresse = ""
        cp = ""
        ville = ""

        if salle_id:
            try:
                s_id = getattr(salle_id, "id", None) or salle_id
                from ...config import is_directus_enabled

                is_real_client = type(client).__name__ == "FFBBDataClient"
                directus_disabled = is_real_client and not is_directus_enabled()
                in_cooldown = (
                    is_real_client
                    and not directus_disabled
                    and get_directus_rate_limiter().cooldown_remaining() > 0
                )

                salle_loaded = False
                if not directus_disabled and not in_cooldown:
                    try:
                        salle = await client.get_salle_async(str(s_id))
                        if salle:
                            nom = (
                                getattr(salle, "libelle", "")
                                or getattr(salle, "nom", "")
                                or ""
                            )
                            adresse = getattr(salle, "adresse", "") or ""
                            cp = (
                                getattr(salle, "codePostal", "")
                                or getattr(salle, "cp", "")
                                or ""
                            )
                            ville = getattr(salle, "ville", "") or ""
                            salle_loaded = bool(nom or adresse or cp or ville)
                    except Exception:
                        logger.debug(
                            "Fallback Meilisearch salle %s après échec Directus",
                            s_id,
                        )

                if not salle_loaded and (directus_disabled or is_real_client):
                    salle_hit = await salle_from_meilisearch(str(s_id))
                    if salle_hit:
                        nom = str(
                            salle_hit.get("libelle") or salle_hit.get("nom") or ""
                        ).strip()
                        adresse = str(salle_hit.get("adresse") or "").strip()
                        commune = salle_hit.get("commune") or {}
                        carto = salle_hit.get("cartographie") or {}
                        if isinstance(commune, dict):
                            cp = str(
                                commune.get("codePostal")
                                or commune.get("code_postal")
                                or ""
                            ).strip()
                            ville = str(commune.get("libelle") or "").strip()
                        if (not cp or not ville) and isinstance(carto, dict):
                            cp = cp or str(carto.get("codePostal") or "").strip()
                            ville = ville or str(carto.get("ville") or "").strip()
            except Exception:
                logger.debug(
                    "Erreur lors de la récupération async des détails de la salle"
                )

        if salle_id and (not cp or not ville):
            try:
                s_id_str = str(getattr(salle_id, "id", None) or salle_id)
                queries = [adresse] if adresse else []
                if nom:
                    queries.append(nom)
                for q in queries:
                    res = await client.search_salles_async(q)
                    if res and getattr(res, "hits", None):
                        for h in res.hits:
                            carto_id = getattr(
                                getattr(h, "cartographie", None), "cartographie_id", ""
                            )
                            if (
                                carto_id == f"S-{s_id_str}"
                                or str(getattr(h, "id", "")) == s_id_str
                            ):
                                c = getattr(h, "commune", None)
                                if c:
                                    cp = (
                                        getattr(c, "code_postal", "")
                                        or getattr(c, "codePostal", "")
                                        or ""
                                    )
                                    ville = getattr(c, "libelle", "") or ""
                                break
                    if cp and ville:
                        break
            except Exception:
                logger.debug(
                    "Erreur lors de la recherche complémentaire async de la salle"
                )

        if org_id and (not cp or not ville or not nom or not adresse):
            try:
                org = await get_cached_organisme_async(client, org_id)
                if org:
                    o_salle = getattr(org, "salle", None)
                    if o_salle:
                        if not nom:
                            nom = (
                                getattr(o_salle, "libelle", "")
                                or getattr(o_salle, "nom", "")
                                or ""
                            )
                        if not adresse:
                            adresse = getattr(o_salle, "adresse", "") or ""
                        c = getattr(o_salle, "commune", None)
                        if c:
                            if not cp:
                                cp = (
                                    getattr(c, "codePostal", "")
                                    or getattr(c, "code_postal", "")
                                    or ""
                                )
                            if not ville:
                                ville = getattr(c, "libelle", "") or ""

                    if not cp or not ville:
                        c = getattr(org, "commune", None)
                        if c:
                            if not cp:
                                cp = (
                                    getattr(c, "codePostal", "")
                                    or getattr(c, "code_postal", "")
                                    or ""
                                )
                            if not ville:
                                ville = getattr(c, "libelle", "") or ""
            except Exception:
                logger.debug(
                    "Erreur lors de la récupération async de la salle organisme"
                )

        cp_ville = f"{cp} {ville}".strip()
        parts = [p for p in [nom, adresse, cp_ville] if p]
        if parts:
            res = ", ".join(parts)
            _salle_cache[cache_key] = res
            if s_id_clean:
                _salle_cache[f"salle_{s_id_clean}"] = res
            if org_id_clean and not s_id_clean:
                _salle_cache[f"org_{org_id_clean}"] = res
            return res

        return default_name or "Lieu à confirmer"

    task = asyncio.create_task(_resolve())
    _salle_inflight[inflight_key] = task

    def _cleanup(done_task: asyncio.Task[str]) -> None:
        if _salle_inflight.get(inflight_key) is done_task:
            _salle_inflight.pop(inflight_key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _meili_salle_location(salle: Any) -> str:
    """Formate la salle d'un hit Meilisearch en « Nom, Rue, CP Ville »."""
    if not isinstance(salle, dict):
        return ""
    carto = salle.get("cartographie") or {}
    if not isinstance(carto, dict):
        carto = {}
    cp_ville = f"{carto.get('codePostal') or ''} {carto.get('ville') or ''}".strip()
    parts = [
        str(salle.get("libelle") or salle.get("nom") or "").strip(),
        str(salle.get("adresse") or "").strip(),
        str(salle.get("adresseComplement") or "").strip(),
        cp_ville,
    ]
    return ", ".join(p for p in parts if p)


def _meili_hit_to_match_card(
    hm: dict[str, Any], club_code: str, club_logo_url: str | None
) -> dict[str, Any]:
    """Convertit un hit Meilisearch ffbbserver_rencontres en carte de match normalisée avec logos."""
    org1 = hm.get("idOrganismeEquipe1") or {}
    org2 = hm.get("idOrganismeEquipe2") or {}
    is_h = (org1.get("code") if isinstance(org1, dict) else None) == club_code
    neq1 = hm.get("nomEquipe1", "") or ""
    neq2 = hm.get("nomEquipe2", "") or ""
    p_obj = hm.get("idPoule") or {}
    dt_r = hm.get("date_rencontre") or hm.get("date") or ""
    d_iso = dt_r[:10]
    r1 = hm.get("resultatEquipe1")
    r2 = hm.get("resultatEquipe2")
    r1_int = int(r1) if r1 is not None and str(r1).isdigit() else None
    r2_int = int(r2) if r2 is not None and str(r2).isdigit() else None

    opp_org = org2 if is_h else org1
    opp_logo_id = resolve_organisme_logo_id(opp_org)
    card: dict[str, Any] = {
        "ffbbMatchId": str(hm.get("id")),
        "team": neq1 if is_h else neq2,
        "opponent": neq2 if is_h else neq1,
        "date": format_french_date(d_iso) if d_iso else "",
        "dateISO": d_iso,
        "time": dt_r[11:16],
        "location": _meili_salle_location(hm.get("salle")),
        "isHome": is_h,
        "competition": (hm.get("competitionId") or {}).get("nom", "") or "",
        "poule": p_obj.get("nom", "") or "",
        "pouleId": str(p_obj.get("id", "") or ""),
        "round": hm.get("numeroJournee"),
        "isPlayed": bool(hm.get("joue") or r1_int is not None),
        "scoreLocal": r1_int if is_h else r2_int,
        "scoreOpponent": r2_int if is_h else r1_int,
        "scoreEquipe1": r1_int,
        "scoreEquipe2": r2_int,
        "competitionUrl": hm.get("url_competition", "") or "",
        "teamLogo": club_logo_url,
    }
    if opp_logo_id:
        card["opponentLogo"] = f"/api/v1/assets/{opp_logo_id}"
    opp_org_id = relation_id(opp_org)
    if opp_org_id:
        card["opponentOrganismeId"] = opp_org_id
    _set_engagement_ids(card, hm)
    return card


def _set_engagement_ids(card: dict[str, Any], row: dict[str, Any]) -> None:
    """Reporte les engagements FFBB (équipe 1 = domicile) sur une carte qui n'en a pas."""
    for key in ("idEngagementEquipe1", "idEngagementEquipe2"):
        engagement_id = relation_id(row.get(key))
        if engagement_id and not card.get(key):
            card[key] = engagement_id


def _merge_official_poule_rencontres_to_club(
    matches_list: list[dict[str, Any]],
    poule_rencontres_by_pid: dict[str, list[dict[str, Any]]],
    club_name: str,
    club_logo_url: str | None,
    date_min_iso: str,
    date_max_iso: str,
    organisme_id: int | str | None = None,
    poule_meta_seed: dict[str, dict[str, str]] | None = None,
) -> bool:
    """Complète ``matches_list`` avec les rencontres officielles FFBB (SportsRegions / archive).

    Appelée avant Score'n'co pour que les journées hors fenêtre Meilisearch portent
    les noms d'équipes officiels FFBB ; Score'n'co ne fait ensuite qu'enrichir horaires/salles.
    """
    if not poule_rencontres_by_pid:
        return False

    poule_meta: dict[str, dict[str, str]] = {
        str(k): {
            "competition": str(v.get("competition") or ""),
            "poule": str(v.get("poule") or ""),
            "competitionUrl": str(v.get("competitionUrl") or ""),
        }
        for k, v in (poule_meta_seed or {}).items()
        if k
    }
    poule_teams: dict[str, set[str]] = {}
    opp_logos: dict[str, str] = {}
    for m in matches_list:
        pid = str(m.get("pouleId") or "")
        if pid:
            entry = poule_meta.setdefault(
                pid, {"competition": "", "poule": "", "competitionUrl": ""}
            )
            for field in ("competition", "poule", "competitionUrl"):
                if not entry.get(field) and m.get(field):
                    entry[field] = str(m[field])
        if pid and m.get("team"):
            poule_teams.setdefault(pid, set()).add(str(m["team"]))
        opp = _norm_team_label(str(m.get("opponent") or ""))
        logo = str(m.get("opponentLogo") or "")
        if opp and logo and opp not in opp_logos:
            opp_logos[opp] = logo

    changed = False
    for pid, rows in poule_rencontres_by_pid.items():
        if not pid or not rows:
            continue
        meta = poule_meta.get(pid) or {}
        known_club_teams = poule_teams.get(pid) or set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or "")
            if not rid or rid.startswith("sc_"):
                continue
            dt_r = str(r.get("date_rencontre") or r.get("date") or "")
            d_iso = dt_r[:10]
            if not d_iso or d_iso == "1970-01-01":
                continue
            if (date_min_iso and d_iso < date_min_iso) or (
                date_max_iso and d_iso > date_max_iso
            ):
                continue

            neq1 = str(r.get("nomEquipe1") or "").strip()
            neq2 = str(r.get("nomEquipe2") or "").strip()
            if not neq1 or not neq2:
                continue
            target_oid = str(organisme_id or "").strip()
            raw_org1 = r.get("idOrganismeEquipe1")
            raw_org2 = r.get("idOrganismeEquipe2")
            oid1 = str(
                raw_org1.get("id") if isinstance(raw_org1, dict) else (raw_org1 or "")
            ).strip()
            oid2 = str(
                raw_org2.get("id") if isinstance(raw_org2, dict) else (raw_org2 or "")
            ).strip()
            if target_oid and (oid1 or oid2):
                # Priorité absolue à l'ID organisme FFBB officiel : zéro ambiguïté.
                m1 = oid1 == target_oid
                m2 = oid2 == target_oid
            else:
                # Repli strict uniquement pour les sources sans ID organisme (ex: HTML SportsRegions).
                m1 = teams_match(neq1, club_name) or any(
                    teams_match(neq1, t) for t in known_club_teams
                )
                m2 = teams_match(neq2, club_name) or any(
                    teams_match(neq2, t) for t in known_club_teams
                )
            if not m1 and not m2:
                continue
            is_home = bool(m1 and not m2) or bool(m1 and m2)
            team_label = neq1 if is_home else neq2
            opp_name = neq2 if is_home else neq1
            opp_org_id = (oid2 if is_home else oid1) or ""

            r1_raw = r.get("resultatEquipe1")
            r2_raw = r.get("resultatEquipe2")
            r1_int = (
                int(r1_raw)
                if r1_raw is not None and str(r1_raw).lstrip("-").isdigit()
                else None
            )
            r2_int = (
                int(r2_raw)
                if r2_raw is not None and str(r2_raw).lstrip("-").isdigit()
                else None
            )
            is_played = (
                bool(r.get("joue")) and r1_int is not None and r2_int is not None
            )
            horaire = str(r.get("horaire") or "").strip()
            if not horaire and len(dt_r) >= 16 and dt_r[11:16] not in ("", "00:00"):
                horaire = dt_r[11:16]
            location = str(r.get("location") or "").strip() or _meili_salle_location(
                r.get("salle")
            )

            existing = next(
                (
                    card
                    for card in matches_list
                    if card.get("ffbbMatchId") == rid
                    or (
                        card.get("dateISO") == d_iso
                        and card.get("pouleId") == pid
                        and bool(card.get("isHome")) == is_home
                        and (
                            teams_match(str(card.get("opponent") or ""), opp_name)
                            or teams_match_loose(
                                str(card.get("opponent") or ""), opp_name
                            )
                        )
                    )
                ),
                None,
            )
            if existing is not None:
                if not existing.get("round") and r.get("numeroJournee"):
                    existing["round"] = str(r.get("numeroJournee"))
                    changed = True
                if opp_org_id and not existing.get("opponentOrganismeId"):
                    existing["opponentOrganismeId"] = opp_org_id
                    changed = True
                _set_engagement_ids(existing, r)
                if not existing.get("competition") and meta.get("competition"):
                    existing["competition"] = meta["competition"]
                    changed = True
                if not existing.get("poule") and meta.get("poule"):
                    existing["poule"] = meta["poule"]
                    changed = True
                if not existing.get("isPlayed") and is_played:
                    existing["isPlayed"] = True
                    existing["scoreEquipe1"] = r1_int
                    existing["scoreEquipe2"] = r2_int
                    existing["scoreLocal"] = r1_int if is_home else r2_int
                    existing["scoreOpponent"] = r2_int if is_home else r1_int
                    changed = True
                continue

            card: dict[str, Any] = {
                "ffbbMatchId": rid,
                "team": team_label,
                "opponent": opp_name,
                "date": format_french_date(d_iso),
                "dateISO": d_iso,
                "time": horaire or "00:00",
                "location": location,
                "isHome": is_home,
                "competition": meta.get("competition", ""),
                "poule": meta.get("poule", ""),
                "pouleId": pid,
                "round": str(r.get("numeroJournee") or "") or None,
                "isPlayed": is_played,
                "scoreLocal": (r1_int if is_home else r2_int) if is_played else None,
                "scoreOpponent": (r2_int if is_home else r1_int) if is_played else None,
                "scoreEquipe1": r1_int if is_played else None,
                "scoreEquipe2": r2_int if is_played else None,
                "competitionUrl": meta.get("competitionUrl", ""),
                "teamLogo": club_logo_url,
            }
            opp_logo = opp_logos.get(_norm_team_label(opp_name))
            if not opp_logo:
                for known_opp, known_logo in opp_logos.items():
                    if teams_match(known_opp, opp_name):
                        opp_logo = known_logo
                        break
            if opp_logo:
                card["opponentLogo"] = opp_logo
            if opp_org_id:
                card["opponentOrganismeId"] = opp_org_id
            _set_engagement_ids(card, r)
            matches_list.append(card)
            changed = True
    return changed


def _ffbb_competition_path(raw_url: Any) -> str:
    """Retourne un chemin relatif pour une URL officielle FFBB uniquement."""
    value = str(raw_url or "").strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    path = parsed.path or "/"
    if (
        parsed.scheme.lower() != "https"
        or (hostname or "").lower() != "competitions.ffbb.com"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
    ):
        return ""
    return f"{path}?{parsed.query}" if parsed.query else path


def _merge_scorenco_club_events(
    matches_list: list[dict[str, Any]],
    sc_events: list[dict[str, Any]],
    club_name: str,
    club_logo_url: str | None,
) -> bool:
    """Enrichit et complète ``matches_list`` avec les événements Score'n'co (hors fenêtre J+7)."""
    if not sc_events:
        return False

    poule_meta: dict[str, dict[str, str]] = {}
    opp_logos: dict[str, str] = {}
    official_opps_by_poule: dict[str, set[str]] = {}
    for m in matches_list:
        pid = str(m.get("pouleId") or "")
        if pid and pid not in poule_meta:
            poule_meta[pid] = {
                "competition": str(m.get("competition") or ""),
                "poule": str(m.get("poule") or ""),
                "team": str(m.get("team") or ""),
            }
        opp_raw = str(m.get("opponent") or "").strip()
        if pid and opp_raw and not str(m.get("ffbbMatchId") or "").startswith("sc_"):
            official_opps_by_poule.setdefault(pid, set()).add(opp_raw)
        opp = " ".join(opp_raw.upper().split())
        logo = str(m.get("opponentLogo") or "")
        if opp and logo and opp not in opp_logos:
            opp_logos[opp] = logo

    changed = False
    opp_aliases: dict[tuple[str, str], str] = {}
    sc_cards: list[dict[str, Any]] = []
    for ev in sc_events:
        if not isinstance(ev, dict):
            continue
        teams_raw = [t for t in (ev.get("teams") or []) if isinstance(t, dict)]
        home_t = next((t for t in teams_raw if t.get("role") == "home"), None)
        away_t = next((t for t in teams_raw if t.get("role") == "away"), None)
        if not home_t or not away_t:
            continue

        is_home = int(home_t.get("is_team_of_club") or 0) == 1
        is_away = int(away_t.get("is_team_of_club") or 0) == 1
        if not is_home and not is_away:
            if teams_match(str(home_t.get("name_in_competition") or ""), club_name):
                is_home = True
            elif teams_match(str(away_t.get("name_in_competition") or ""), club_name):
                is_away = True
            else:
                continue

        our_t = home_t if is_home else away_t
        opp_t = away_t if is_home else home_t
        raw_comp = ev.get("competition")
        comp: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
        pid = extract_poule_id_from_fede_url(comp.get("fede_url"))
        dt_iso_full, sc_hhmm = scorenco_time_to_paris(
            str(ev.get("date") or ""), ev.get("time")
        )
        d_iso = dt_iso_full[:10]
        if not d_iso or d_iso == "1970-01-01":
            continue

        meta = poule_meta.get(pid) or {}
        name_in_club = str(our_t.get("name_in_club") or "").strip()
        team_label = str(
            meta.get("team")
            or (f"{club_name} - {name_in_club}" if name_in_club else club_name)
        )
        # Libellé Score'n'co de NOTRE équipe : sert à ne pas enrichir la mauvaise carte
        # quand un club aligne plusieurs équipes le même jour dans la même poule.
        our_label = str(
            our_t.get("name_in_competition") or name_in_club or club_name
        ).strip()
        opp_name = str(
            opp_t.get("name_in_competition") or opp_t.get("name_in_club") or ""
        ).strip()
        _, sc_location = scorenco_place_to_salle(ev.get("place"))

        s1_raw, s2_raw = home_t.get("score"), away_t.get("score")
        s1_int = (
            int(s1_raw)
            if s1_raw is not None and str(s1_raw).lstrip("-").isdigit()
            else None
        )
        s2_int = (
            int(s2_raw)
            if s2_raw is not None and str(s2_raw).lstrip("-").isdigit()
            else None
        )
        is_played = (
            ev.get("status") == "finish" and s1_int is not None and s2_int is not None
        )

        def _card_score(card: dict[str, Any]) -> int:
            card_team = str(card.get("team") or "")
            card_opp = str(card.get("opponent") or "")
            ours = (
                2
                if teams_match(card_team, our_label)
                else (1 if teams_match_loose(card_team, our_label) else 0)
            )
            opp = (
                2
                if teams_match(card_opp, opp_name)
                else (1 if teams_match_loose(card_opp, opp_name) else 0)
            )
            return ours + opp if ours and opp else 0

        same_day = [
            card
            for card in matches_list
            if card.get("dateISO") == d_iso
            and (not pid or not card.get("pouleId") or card.get("pouleId") == pid)
        ]
        scored_cards = sorted(
            ((_card_score(card), card) for card in same_day),
            key=lambda pair: pair[0],
            reverse=True,
        )
        existing: dict[str, Any] | None = None
        if scored_cards and scored_cards[0][0] > 0:
            if len(scored_cards) == 1 or scored_cards[0][0] > scored_cards[1][0]:
                existing = scored_cards[0][1]
        if existing is None:
            # Repli : une seule carte ce jour-là dans la poule avec le même adversaire.
            # On n'exige pas notre équipe : Score'n'co numérote parfois différemment la
            # même équipe (mesuré NM3 : « - 3 » côté SC, « - 2 » côté FFBB), et refuser
            # la fusion fait réapparaître la rencontre en double. En revanche, si la
            # carte a déjà une heure connue et différente, c'est un autre match (deux
            # équipes du club contre le même adversaire) : on ne fusionne pas.
            same_opponent = [
                card
                for card in same_day
                if teams_match_loose(str(card.get("opponent") or ""), opp_name)
            ]
            if len(same_opponent) == 1:
                only = same_opponent[0]
                card_time = str(only.get("time") or "")
                known_time = card_time not in ("", "00:00")
                # Heure connue des deux côtés et identique = même rencontre. Heure inconnue
                # sur la carte = on peut la compléter. Sinon (heures différentes, ou heure
                # Score'n'co absente face à une heure FFBB connue), on ne peut pas confirmer
                # que c'est le même match : ne pas transférer salle, score ni statut.
                if not known_time or (sc_hhmm and card_time == sc_hhmm):
                    existing = only
        if existing is None and pid:
            # Repli créneau équipe : dans une même poule, une équipe du club ne joue
            # pas deux matchs différents le même jour au même statut domicile/extérieur
            # et à la même heure (couvre les libellés Score'n'co aberrants ex: « U11 M1 »).
            same_team_slot = [
                card
                for card in same_day
                if card.get("pouleId") == pid
                and bool(card.get("isHome")) == is_home
                and teams_match(str(card.get("team") or ""), team_label)
                and (
                    str(card.get("time") or "") in ("", "00:00")
                    or (sc_hhmm and str(card.get("time") or "") == sc_hhmm)
                )
            ]
            if len(same_team_slot) == 1:
                existing = same_team_slot[0]
        team_ids = {
            "idScorencoEquipe1": str(home_t.get("team_id") or ""),
            "idScorencoEquipe2": str(away_t.get("team_id") or ""),
        }
        if existing is not None:
            if bool(existing.get("isHome")) != is_home:
                # Domicile/extérieur inversé entre les deux sources : on croise les ids.
                team_ids = dict(zip(team_ids, reversed(team_ids.values())))
            for key, team_id in team_ids.items():
                if team_id and not existing.get(key):
                    existing[key] = team_id
                    changed = True
            existing_opp = str(existing.get("opponent") or "")
            if pid and opp_name and existing_opp:
                opp_aliases.setdefault((pid, _norm_team_label(opp_name)), existing_opp)
            if str(existing.get("time") or "") in ("", "00:00") and sc_hhmm:
                existing["time"] = sc_hhmm
                changed = True
            if not existing.get("location") and sc_location:
                existing["location"] = sc_location
                changed = True
            if not existing.get("isPlayed") and is_played:
                existing["isPlayed"] = True
                existing["scoreEquipe1"] = s1_int
                existing["scoreEquipe2"] = s2_int
                existing["scoreLocal"] = s1_int if existing.get("isHome") else s2_int
                existing["scoreOpponent"] = s2_int if existing.get("isHome") else s1_int
                changed = True
            continue

        rnd_obj = ev.get("round")
        rnd_rank = str(rnd_obj.get("rank") or "") if isinstance(rnd_obj, dict) else ""
        fede_url = str(comp.get("fede_url") or "")
        comp_path = _ffbb_competition_path(fede_url)
        card: dict[str, Any] = {
            "ffbbMatchId": f"sc_{ev.get('id')}",
            "team": team_label,
            "opponent": opp_name,
            "date": format_french_date(d_iso),
            "dateISO": d_iso,
            "time": sc_hhmm or "00:00",
            "location": sc_location,
            "isHome": is_home,
            "competition": str(
                meta.get("competition")
                or ev.get("level_name")
                or comp.get("phase")
                or comp.get("name")
                or ""
            ),
            "poule": str(meta.get("poule") or comp.get("pool") or ""),
            "pouleId": pid,
            "round": rnd_rank or None,
            "isPlayed": is_played,
            "scoreLocal": (s1_int if is_home else s2_int) if is_played else None,
            "scoreOpponent": (s2_int if is_home else s1_int) if is_played else None,
            "scoreEquipe1": s1_int if is_played else None,
            "scoreEquipe2": s2_int if is_played else None,
            "competitionUrl": comp_path,
            "teamLogo": club_logo_url,
            **{key: team_id for key, team_id in team_ids.items() if team_id},
        }
        opp_norm = " ".join(opp_name.upper().split())
        opp_logo = opp_logos.get(opp_norm) or str(opp_t.get("logo") or "")
        if not opp_logo:
            for known_opp, known_logo in opp_logos.items():
                if teams_match(known_opp, opp_name):
                    opp_logo = known_logo
                    break
        if opp_logo:
            card["opponentLogo"] = opp_logo
        matches_list.append(card)
        sc_cards.append(card)
        changed = True

    # Harmonise les adversaires Score'n'co avec le nom officiel FFBB appris dans la même poule
    for card in sc_cards:
        cpid = str(card.get("pouleId") or "")
        official = opp_aliases.get((cpid, _norm_team_label(card["opponent"])))
        if not official and cpid:
            known = official_opps_by_poule.get(cpid) or set()
            # Uniquement teams_match (strict) : teams_match_loose confondrait deux
            # clubs partageant des mots-clés communs (ex: CLERMONT BASKET vs
            # IE - CTC CLERMONT SUD GERGOVIE BASKET).
            cands = [o for o in known if teams_match(o, card["opponent"])]
            if len(cands) == 1:
                official = cands[0]
        if official:
            card["opponent"] = official
    return changed


def _norm_team_label(name: str) -> str:
    return " ".join(str(name or "").upper().split())


def _filter_club_matches(
    matches_list: list[dict[str, Any]],
    team: str | None,
    date_from: date | None,
    date_to: date | None,
) -> list[dict[str, Any]]:
    """Filtre par période et équipe, puis trie les matchs par date et heure."""
    if date_from is not None or date_to is not None:
        matches_list = [
            m
            for m in matches_list
            if m.get("dateISO")
            and (date_from is None or date.fromisoformat(m["dateISO"]) >= date_from)
            and (date_to is None or date.fromisoformat(m["dateISO"]) <= date_to)
        ]
    if team and team != "ALL":
        target_team = team.strip().upper()
        matches_list = [
            m
            for m in matches_list
            if target_team in str(m.get("team") or "").upper()
            or target_team
            in normalize_team_name(
                str(m.get("team") or ""), str(m.get("competition") or "")
            ).upper()
        ]
    matches_list.sort(key=lambda x: (x.get("dateISO", ""), x.get("time", "")))
    return matches_list


_DIRECTUS_FASTPATH_RENCONTRES_FIELDS: list[str] = [
    "id",
    "date_rencontre",
    "horaire",
    "nomEquipe1",
    "nomEquipe2",
    "numeroJournee",
    "resultatEquipe1",
    "resultatEquipe2",
    "joue",
    "url_competition",
    "competitionId.id",
    "competitionId.nom",
    "idPoule.id",
    "idPoule.nom",
    "idOrganismeEquipe1.id",
    "idOrganismeEquipe1.logo.id",
    "idOrganismeEquipe2.id",
    "idOrganismeEquipe2.logo.id",
    "salle.id",
    "salle.libelle",
    "salle.adresse",
    "salle.commune.codePostal",
    "salle.commune.libelle",
]


def _in_date_range(d: date, date_from: date | None, date_to: date | None) -> bool:
    return (date_from is None or d >= date_from) and (date_to is None or d <= date_to)


def _parse_match_time(horaire: str, date_raw: str) -> str:
    """Extrait l'heure HH:MM depuis un champ horaire FFBB ou une date ISO/SQL."""
    cleaned_horaire = horaire.strip()
    if cleaned_horaire and cleaned_horaire not in ("0", "00:00", "00h00"):
        h_clean = re.sub(r"[hH:]", "", cleaned_horaire).strip()
        if len(h_clean) == 4:
            return f"{h_clean[:2]}:{h_clean[2:]}"
        if len(h_clean) == 2:
            return f"{h_clean}:00"
        return ""
    if "T" in date_raw and len(date_raw) >= 16:
        time_part = date_raw[11:16]
        if time_part != "00:00":
            return time_part
    if " " in date_raw:
        time_part = date_raw.split(" ")[1][:5]
        if ":" in time_part and time_part not in ("00:00", "00:00:00"):
            return time_part
    return ""


def _parse_team_metadata(local_team_raw: str, comp_nom: str) -> tuple[str, str, int]:
    """Déduit (catégorie, sexe, numéro d'équipe) à partir du libellé et de la compétition."""
    combined = f"{local_team_raw} {comp_nom}".strip()
    parsed_cat = parse_categorie(combined)
    team_category = parsed_cat.categorie or "SENIOR"
    team_gender = parsed_cat.sexe or "M"
    if "MIXTE" in combined.upper():
        team_gender = "MIXTE"
    m_num = re.search(r"[- ](\d+)$", (local_team_raw or "").strip())
    team_num = (
        int(m_num.group(1))
        if m_num
        else (parsed_cat.numero_equipe if parsed_cat.numero_equipe else 1)
    )
    return team_category, team_gender, team_num


def _build_match_card_dict(
    *,
    match_id: str,
    team_label: str,
    team_gender: str,
    team_category: str,
    team_num: int,
    opponent: str,
    date_iso: str,
    time_str: str,
    location: str,
    is_home: bool,
    competition: str,
    poule_nom: str,
    poule_id: str,
    round_num: Any,
    is_played: bool,
    res1: Any,
    res2: Any,
    competition_url: str,
    club_logo_url: str | None,
    opponent_logo: str | None,
    opponent_organisme_id: str | None = None,
) -> dict[str, Any]:
    """Construit le dictionnaire canonique d'une carte de match club."""
    card: dict[str, Any] = {
        "ffbbMatchId": match_id,
        "team": team_label,
        "sexe": team_gender,
        "categorie": team_category,
        "numeroEquipe": team_num,
        "opponent": opponent,
        "date": format_french_date(date_iso),
        "dateISO": date_iso,
        "time": time_str,
        "location": location,
        "isHome": is_home,
        "competition": competition,
        "poule": poule_nom,
        "pouleId": poule_id,
        "round": round_num,
        "isPlayed": is_played,
        "scoreLocal": res1 if is_home else res2,
        "scoreOpponent": res2 if is_home else res1,
        "scoreEquipe1": res1,
        "scoreEquipe2": res2,
        "competitionUrl": competition_url,
        "teamLogo": club_logo_url,
    }
    if opponent_logo:
        card["opponentLogo"] = opponent_logo
    opp_oid = str(opponent_organisme_id or "").strip()
    if opp_oid:
        card["opponentOrganismeId"] = opp_oid
    return card


def _build_club_matches_response(
    response: Response,
    organisme_id: int,
    club_name: str,
    matches_list: list[dict[str, Any]],
    *,
    offset: int,
    limit: int | None,
    degraded: bool = False,
) -> dict[str, Any]:
    """Applique le Cache-Control et formate la réponse paginée de `/matches`."""
    response.headers["Cache-Control"] = (
        DEGRADED_CACHE_CONTROL if degraded else match_aware_cache_control(180, 600)
    )
    total_count = len(matches_list)
    paged_matches = (
        matches_list[offset : offset + limit]
        if limit is not None
        else matches_list[offset:]
    )
    return {
        "organisme_id": organisme_id,
        "club": club_name,
        "matches": paged_matches,
        "count": len(paged_matches),
        "total": total_count,
        "pagination": {
            "total": total_count,
            "limit": limit if limit is not None else total_count,
            "offset": offset,
            "has_more": (offset + len(paged_matches)) < total_count,
        },
        **({"degraded": True} if degraded else {}),
    }


async def _get_club_matches_meilisearch(
    response: Response,
    organisme_id: int,
    *,
    team: str | None,
    limit: int | None,
    offset: int,
    date_from: date | None,
    date_to: date | None,
) -> dict[str, Any]:
    """Pipeline Meilisearch + SportsRegions + Archive SQLite + Score'n'co (mode sans Directus)."""
    org_hit = await organisme_from_meilisearch(organisme_id)
    if not org_hit:
        raise HTTPException(status_code=404, detail=f"Club {organisme_id} introuvable.")
    club_name = str(org_hit.get("nom", "") or "Club")
    raw_logo = org_hit.get("logo")
    logo_id = raw_logo.get("id") if isinstance(raw_logo, dict) else raw_logo
    club_logo_url = f"/api/v1/assets/{logo_id}" if logo_id else None
    club_code = str(org_hit.get("code", "") or "")
    commune_obj = org_hit.get("commune")
    postal_code = (
        str(commune_obj.get("codePostal") or "")
        if isinstance(commune_obj, dict)
        else ""
    )

    # Sans filtre de dates, on garde la fenêtre passée du contrat (J-14) mais on étend
    # l'horizon à la fin de la saison : Score'n'co publie les horaires validés bien avant
    # l'entrée des rencontres dans la fenêtre glissante Meilisearch (~J+7).
    default_ds, default_de = scorenco_club_window()
    sc_ds = f"{date_from.isoformat()}T00:00:00Z" if date_from else default_ds
    sc_de = f"{date_to.isoformat()}T23:59:59Z" if date_to else default_de
    sc_poule_ids = [
        str((e.get("idPoule") or {}).get("id") or "")
        for e in (org_hit.get("engagements") or [])
        if isinstance(e, dict)
    ]
    sc_poule_ids = [p for p in dict.fromkeys(sc_poule_ids) if p]

    matches_list: list[dict[str, Any]] = []
    sc_events: list[dict[str, Any]] = []
    if club_code:
        meili_task = club_rencontres_from_meilisearch(club_code)
        sc_task = fetch_scorenco_club_events(
            club_name,
            postal_code=postal_code,
            date_start=sc_ds,
            date_end=sc_de,
            poule_ids=sc_poule_ids,
        )
        gather_res = await asyncio.gather(meili_task, sc_task, return_exceptions=True)
        meili_res: Any = gather_res[0]
        sc_res: Any = gather_res[1]
        if isinstance(meili_res, Exception):
            logger.warning("Meilisearch rencontres échoué: %s", meili_res)
        elif isinstance(meili_res, list):
            matches_list.extend(
                _meili_hit_to_match_card(hm, club_code, club_logo_url)
                for hm in meili_res
            )
        if isinstance(sc_res, list):
            sc_events = sc_res
    else:
        sc_events = await fetch_scorenco_club_events(
            club_name,
            postal_code=postal_code,
            date_start=sc_ds,
            date_end=sc_de,
            poule_ids=sc_poule_ids,
        )

    if not sc_events and matches_list:
        first_m = next((m for m in matches_list if m.get("pouleId")), None)
        if first_m:
            sc_events = await fetch_scorenco_club_events(
                club_name,
                postal_code=postal_code,
                sample_poule_id=str(first_m.get("pouleId") or ""),
                sample_team_name=str(first_m.get("team") or ""),
                date_start=sc_ds,
                date_end=sc_de,
                poule_ids=sc_poule_ids,
            )

    # Découvre les poules de phases ultérieures (ex. Phase 3) absentes de Meilisearch
    # via la passerelle SportsRegions pour ne pas manquer les matchs à venir.
    discovered_pids: list[str] = []
    discovered_teams: list[dict[str, Any]] = []
    eng_teams: list[dict[str, Any]] = []
    try:
        eng_teams = [
            {
                "competition": str((e.get("idCompetition") or {}).get("nom") or "")
                if isinstance(e.get("idCompetition"), dict)
                else "",
                "competition_id": str((e.get("idCompetition") or {}).get("id") or "")
                if isinstance(e.get("idCompetition"), dict)
                else "",
                "poule_id": str((e.get("idPoule") or {}).get("id") or "")
                if isinstance(e.get("idPoule"), dict)
                else str(e.get("idPoule") or ""),
                "poule_nom": str((e.get("idPoule") or {}).get("nom") or "")
                if isinstance(e.get("idPoule"), dict)
                else "",
            }
            for e in (org_hit.get("engagements") or [])
            if isinstance(e, dict)
        ]
        discovered_teams = await discover_sportsregions_club_phase_teams(
            club_name, eng_teams
        )
        discovered_pids = [
            str(t.get("poule_id") or "")
            for t in discovered_teams
            if isinstance(t, dict) and t.get("poule_id")
        ]
    except Exception as e:
        logger.debug("Découverte phases SportsRegions %d: %s", int(organisme_id), e)

    poule_meta_seed: dict[str, dict[str, str]] = {}
    for meta_item in eng_teams + discovered_teams:
        if not isinstance(meta_item, dict):
            continue
        mpid = str(meta_item.get("poule_id") or "").strip()
        if not mpid:
            continue
        entry = poule_meta_seed.setdefault(
            mpid, {"competition": "", "poule": "", "competitionUrl": ""}
        )
        comp_val = str(meta_item.get("competition") or "").strip()
        poule_val = str(
            meta_item.get("poule_nom") or meta_item.get("poule") or ""
        ).strip()
        if comp_val and not entry["competition"]:
            entry["competition"] = comp_val
        if poule_val and not entry["poule"]:
            entry["poule"] = poule_val

    # Compléter hors fenêtre Meilisearch avec les sources officielles FFBB
    # (SportsRegions + archive SQLite officielle) AVANT Score'n'co pour que
    # les noms d'équipes FFBB fassent toujours foi.
    active_pids = list(
        dict.fromkeys(
            [str(m.get("pouleId") or "") for m in matches_list if m.get("pouleId")]
            + discovered_pids
            + [
                extract_poule_id_from_fede_url(
                    (ev.get("competition") or {}).get("fede_url")
                    if isinstance(ev.get("competition"), dict)
                    else None
                )
                for ev in sc_events
                if isinstance(ev, dict)
            ]
        )
    )
    active_pids = [p for p in active_pids if p]
    if active_pids:
        sr_results = await asyncio.gather(
            *(fetch_sportsregions_poule_rencontres(p) for p in active_pids),
            return_exceptions=True,
        )
        poule_rows_by_pid: dict[str, list[dict[str, Any]]] = {}
        for active_pid, sr_res in zip(active_pids, sr_results, strict=False):
            rows: list[dict[str, Any]] = []
            if isinstance(sr_res, list):
                rows.extend(sr_res)
            rows.extend(load_archived_rencontres(active_pid))
            if rows:
                poule_rows_by_pid[active_pid] = rows
        _merge_official_poule_rencontres_to_club(
            matches_list,
            poule_rows_by_pid,
            club_name,
            club_logo_url,
            sc_ds[:10],
            sc_de[:10],
            organisme_id=organisme_id,
            poule_meta_seed=poule_meta_seed,
        )

    sc_enriched = _merge_scorenco_club_events(
        matches_list, sc_events, club_name, club_logo_url
    )

    if sc_enriched and matches_list:
        response.headers["X-FFBB-Data-Source"] = "meilisearch+scorenco"
    elif matches_list:
        response.headers["X-FFBB-Data-Source"] = "meilisearch-window"
    matches_list = _filter_club_matches(matches_list, team, date_from, date_to)
    return _build_club_matches_response(
        response,
        organisme_id,
        club_name,
        matches_list,
        offset=offset,
        limit=limit,
        degraded=scorenco_club_incomplete(club_name, postal_code),
    )


async def _try_directus_fastpath_matches(
    client: Any,
    organisme_id: int,
    club_name: str,
    club_logo_url: str | None,
    *,
    team: str | None,
    date_from: date | None,
    date_to: date | None,
) -> list[dict[str, Any]] | None:
    """Fast-path Directus en 1 requête avec jointures. Retourne None si indisponible."""
    raw_api_client: Any = getattr(client, "api_ffbb_client", None)
    if type(raw_api_client).__name__ != "ApiFFBBAppClient":
        return None

    has_date_filter = date_from is not None or date_to is not None
    try:
        import json as _json

        filter_str = _json.dumps(
            {
                "_and": [
                    {"saison": {"_eq": "1037"}},
                    {
                        "_or": [
                            {"idOrganismeEquipe1": {"_eq": str(organisme_id)}},
                            {"idOrganismeEquipe2": {"_eq": str(organisme_id)}},
                        ]
                    },
                ]
            }
        )
        fast_rows = await asyncio.wait_for(
            client.api_ffbb_client._list_directus_items_async(
                "items/ffbbserver_rencontres",
                limit=500,
                fields=_DIRECTUS_FASTPATH_RENCONTRES_FIELDS,
                filter_criteria=filter_str,
            ),
            timeout=6.0,
        )
        if not isinstance(fast_rows, list) or not fast_rows:
            return None

        fast_matches: list[dict[str, Any]] = []
        for row in fast_rows:
            if not isinstance(row, dict):
                continue
            m_id = str(row.get("id") or "")
            if not m_id:
                continue
            org1 = row.get("idOrganismeEquipe1") or {}
            org2 = row.get("idOrganismeEquipe2") or {}
            id_org1 = str(org1.get("id") if isinstance(org1, dict) else org1 or "")
            nom_eq1 = str(row.get("nomEquipe1") or "")
            nom_eq2 = str(row.get("nomEquipe2") or "")
            is_home = (
                id_org1 == str(organisme_id) or club_name.upper() in nom_eq1.upper()
            )
            comp_obj = row.get("competitionId") or {}
            comp_nom = (
                str(comp_obj.get("nom") or "") if isinstance(comp_obj, dict) else ""
            )
            poule_obj = row.get("idPoule") or {}
            poule_id_str = (
                str(poule_obj.get("id") or "")
                if isinstance(poule_obj, dict)
                else str(poule_obj or "")
            )
            poule_nom_str = (
                str(poule_obj.get("nom") or "") if isinstance(poule_obj, dict) else ""
            )

            local_team_raw = nom_eq1 if is_home else nom_eq2
            opp_team_raw = nom_eq2 if is_home else nom_eq1
            scba_team = normalize_team_name(local_team_raw, comp_nom)
            opponent = clean_opponent_name(opp_team_raw)
            if team and team != "ALL" and team.upper() not in scba_team.upper():
                continue

            date_raw = str(row.get("date_rencontre") or "")
            date_iso = (
                date_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", date_raw) else ""
            )
            if (
                has_date_filter
                and date_iso
                and not _in_date_range(date.fromisoformat(date_iso), date_from, date_to)
            ):
                continue

            time_str = _parse_match_time(str(row.get("horaire") or ""), date_raw)

            salle_obj = row.get("salle") or {}
            location = ""
            if isinstance(salle_obj, dict) and salle_obj:
                s_nom = str(salle_obj.get("libelle") or "")
                s_adr = str(salle_obj.get("adresse") or "")
                comm = salle_obj.get("commune") or {}
                s_cp = (
                    str(comm.get("codePostal") or "") if isinstance(comm, dict) else ""
                )
                s_ville = (
                    str(comm.get("libelle") or "") if isinstance(comm, dict) else ""
                )
                cp_v = f"{s_cp} {s_ville}".strip()
                parts = [p for p in [s_nom, s_adr, cp_v] if p]
                location = ", ".join(parts)
            if not location:
                location = (
                    "Maison des Sports, Place des Bughes, 63000 Clermont-Ferrand"
                    if (is_home and organisme_id == 9326)
                    else ("Domicile" if is_home else f"Extérieur ({opponent})")
                )

            opp_org = org2 if is_home else org1
            opp_logo_id = resolve_organisme_logo_id(opp_org)
            opponent_logo = f"/api/v1/assets/{opp_logo_id}" if opp_logo_id else None

            team_category, team_gender, team_num = _parse_team_metadata(
                local_team_raw, comp_nom
            )
            res1 = row.get("resultatEquipe1")
            res2 = row.get("resultatEquipe2")
            is_played = bool(
                row.get("joue", False) or res1 is not None or res2 is not None
            )

            fast_matches.append(
                _build_match_card_dict(
                    match_id=m_id,
                    team_label=scba_team,
                    team_gender=team_gender,
                    team_category=team_category,
                    team_num=team_num,
                    opponent=opponent,
                    date_iso=date_iso,
                    time_str=time_str,
                    location=location,
                    is_home=is_home,
                    competition=comp_nom,
                    poule_nom=poule_nom_str,
                    poule_id=poule_id_str,
                    round_num=row.get("numeroJournee"),
                    is_played=is_played,
                    res1=res1,
                    res2=res2,
                    competition_url=str(row.get("url_competition") or ""),
                    club_logo_url=club_logo_url,
                    opponent_logo=opponent_logo,
                    opponent_organisme_id=relation_id(opp_org) or None,
                )
            )

        fast_matches.sort(key=lambda x: (x.get("dateISO", ""), x.get("time", "")))
        return fast_matches
    except Exception as e:
        logger.debug(
            "Fast-path Directus rencontres échoué pour %d: %s", int(organisme_id), e
        )
        return None


async def _collect_directus_candidate_matches(
    client: Any,
    engagements: list[Any],
    organisme_id: int,
    club_name: str,
    *,
    date_from: date | None,
    date_to: date | None,
) -> list[tuple[str, str, str, str, bool, bool]]:
    """Récupère les poules du club (concurrence max 2) et extrait les rencontres candidates."""
    poule_meta: dict[int, dict[str, Any]] = {}
    for eng in engagements:
        poule_obj = getattr(eng, "idPoule", None)
        comp_obj = getattr(eng, "idCompetition", None)
        poule_id_raw = getattr(poule_obj, "id", None) or (
            str(poule_obj) if poule_obj else None
        )
        if not poule_id_raw:
            continue
        try:
            pid = int(poule_id_raw)
        except Exception:
            continue

        comp_nom = getattr(comp_obj, "nom", "") or ""
        comp_id = getattr(comp_obj, "id", None) or getattr(
            comp_obj, "competition_origine", None
        )
        if pid not in poule_meta:
            poule_meta[pid] = {
                "comp_nom": comp_nom,
                "comp_id": int(comp_id) if comp_id else None,
            }

    sem_poule = asyncio.Semaphore(2)

    async def _fetch_poule(pid: int) -> tuple[int, Any]:
        async with sem_poule:
            try:
                p = await client.get_poule_async(pid)
                return pid, p
            except Exception:
                return pid, None

    poule_results = await asyncio.gather(*(_fetch_poule(pid) for pid in poule_meta))
    poules_by_id = dict(poule_results)

    poule_name_cache: dict[str, str] = {}
    missing_comp_tasks = [
        (pid, poule_meta[pid]["comp_id"])
        for pid, p in poules_by_id.items()
        if p and not getattr(p, "nom", None) and poule_meta[pid]["comp_id"]
    ]
    if missing_comp_tasks:

        async def _fetch_comp_poule_name(pid: int, cid: int) -> tuple[int, str]:
            try:
                comp_data = await client.get_competition_async(cid)
                if comp_data and getattr(comp_data, "poules", None):
                    for cp in comp_data.poules:
                        if str(getattr(cp, "id", "")) == str(pid):
                            return pid, getattr(cp, "nom", "") or ""
            except Exception:
                logger.debug(
                    "Erreur lors de la résolution du nom de poule via la compétition"
                )
            return pid, ""

        comp_results = await asyncio.gather(
            *(_fetch_comp_poule_name(p, c) for p, c in missing_comp_tasks)
        )
        for pid, resolved_nom in comp_results:
            if resolved_nom:
                poule_name_cache[str(pid)] = resolved_nom

    has_date_filter = date_from is not None or date_to is not None
    candidate_matches: list[tuple[str, str, str, str, bool, bool]] = []
    seen_match_ids: set[str] = set()

    for pid, poule in poules_by_id.items():
        if not poule:
            continue
        rencontres = getattr(poule, "rencontres", []) or []
        comp_nom = poule_meta[pid]["comp_nom"]
        poule_nom = getattr(poule, "nom", None) or poule_name_cache.get(str(pid), "")

        for m in rencontres:
            m_id = str(getattr(m, "id", "") or "")
            if not m_id or m_id in seen_match_ids:
                continue

            nom_eq1 = getattr(m, "nomEquipe1", "") or ""
            nom_eq2 = getattr(m, "nomEquipe2", "") or ""
            id_org1 = str(getattr(m, "idOrganismeEquipe1", "") or "")
            id_org2 = str(getattr(m, "idOrganismeEquipe2", "") or "")

            is_club1 = (
                id_org1 == str(organisme_id) or club_name.upper() in nom_eq1.upper()
            )
            is_club2 = (
                id_org2 == str(organisme_id) or club_name.upper() in nom_eq2.upper()
            )
            if not is_club1 and not is_club2:
                continue

            # Pré-filtre sur la date connue de la poule pour éviter de charger le
            # détail des rencontres hors période (1970 = date absente, revérifiée
            # sur la fiche détaillée en fin de traitement).
            poule_date = getattr(m, "date_rencontre", None)
            if (
                has_date_filter
                and isinstance(poule_date, datetime)
                and poule_date.year > 1970
                and not _in_date_range(poule_date.date(), date_from, date_to)
            ):
                continue

            seen_match_ids.add(m_id)
            candidate_matches.append(
                (m_id, comp_nom, str(pid), poule_nom or "", is_club1, is_club2)
            )

    return candidate_matches


async def _build_directus_n_plus_1_match_cards(
    client: Any,
    candidate_matches: list[tuple[str, str, str, str, bool, bool]],
    organisme_id: int,
    club_logo_url: str | None,
    *,
    team: str | None,
) -> list[dict[str, Any]]:
    """Charge les fiches rencontres détaillées (concurrence max 2) et construit les cartes."""
    sem_rencontre = asyncio.Semaphore(2)

    async def _fetch_full_rencontre(
        item: tuple[str, str, str, str, bool, bool],
    ) -> dict[str, Any] | None:
        m_id, comp_nom, poule_id, poule_nom, is_club1, is_club2 = item
        async with sem_rencontre:
            try:
                full_r = await client.get_rencontre_async(m_id)
                return {
                    "raw_match": full_r,
                    "comp_nom": comp_nom,
                    "poule_id": poule_id,
                    "poule_nom": poule_nom,
                    "is_club1": is_club1,
                    "is_club2": is_club2,
                }
            except Exception:
                return None

    detailed_items = await asyncio.gather(
        *(_fetch_full_rencontre(c) for c in candidate_matches)
    )

    resolve_salle_fn = api_attr(
        "resolve_exact_salle_address_async", resolve_exact_salle_address_async
    )

    async def _resolve_opp_logo(opp_org_id: Any) -> str | None:
        if not opp_org_id:
            return None
        s_opp_org = str(opp_org_id)
        if s_opp_org in _logo_cache:
            cached_logo = _logo_cache[s_opp_org]
            return str(cached_logo) if cached_logo is not None else None
        try:
            opp_org = await get_cached_organisme_async(client, opp_org_id)
            opp_logo_id = resolve_organisme_logo_id(opp_org)
            logo_url = f"/api/v1/assets/{opp_logo_id}" if opp_logo_id else None
            _logo_cache[s_opp_org] = logo_url
            return logo_url
        except Exception:
            _logo_cache[s_opp_org] = None
            return None

    async def _build_card(item: dict[str, Any]) -> dict[str, Any] | None:
        m = item["raw_match"]
        if not m:
            return None
        comp_nom = item["comp_nom"]
        poule_id = item.get("poule_id", "")
        poule_nom = item.get("poule_nom", "")
        is_home = item["is_club1"]

        nom_eq1 = getattr(m, "nomEquipe1", "") or ""
        nom_eq2 = getattr(m, "nomEquipe2", "") or ""
        id_org1_raw = getattr(m, "idOrganismeEquipe1", None)
        id_org2_raw = getattr(m, "idOrganismeEquipe2", None)
        m_id = str(getattr(m, "id", ""))

        local_team_raw = nom_eq1 if is_home else nom_eq2
        opp_team_raw = nom_eq2 if is_home else nom_eq1
        opp_org_id = id_org2_raw if is_home else id_org1_raw

        scba_team = normalize_team_name(local_team_raw, comp_nom)
        opponent = clean_opponent_name(opp_team_raw)
        if team and team != "ALL" and team.upper() not in scba_team.upper():
            return None

        date_raw = str(getattr(m, "date_rencontre", "") or getattr(m, "date", "") or "")
        date_iso = date_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", date_raw) else ""
        time_str = _parse_match_time(str(getattr(m, "horaire", "") or ""), date_raw)

        salle_id = getattr(m, "salle", None)
        if is_home:
            fallback_name = (
                "Maison des Sports, Place des Bughes, 63000 Clermont-Ferrand"
                if organisme_id == 9326
                else "Domicile"
            )
            salle_coro = resolve_salle_fn(
                client,
                salle_id=salle_id,
                org_id=organisme_id,
                default_name=fallback_name,
            )
        else:
            salle_coro = resolve_salle_fn(
                client,
                salle_id=salle_id,
                org_id=opp_org_id,
                default_name=f"Extérieur ({opponent})",
            )

        location, opponent_logo = await asyncio.gather(
            salle_coro, _resolve_opp_logo(opp_org_id)
        )
        team_category, team_gender, team_num = _parse_team_metadata(
            local_team_raw, comp_nom
        )
        res1 = getattr(m, "resultatEquipe1", None)
        res2 = getattr(m, "resultatEquipe2", None)
        is_played = bool(
            getattr(m, "joue", False) or res1 is not None or res2 is not None
        )

        return _build_match_card_dict(
            match_id=m_id,
            team_label=scba_team,
            team_gender=team_gender,
            team_category=team_category,
            team_num=team_num,
            opponent=opponent,
            date_iso=date_iso,
            time_str=time_str,
            location=location,
            is_home=is_home,
            competition=comp_nom,
            poule_nom=poule_nom,
            poule_id=poule_id,
            round_num=(
                getattr(m, "numeroJournee", None) or getattr(m, "numero_journee", None)
            ),
            is_played=is_played,
            res1=res1,
            res2=res2,
            competition_url=getattr(m, "url_competition", "") or "",
            club_logo_url=club_logo_url,
            opponent_logo=opponent_logo,
            opponent_organisme_id=relation_id(opp_org_id) or None,
        )

    built_matches = await asyncio.gather(
        *(_build_card(item) for item in detailed_items if item)
    )
    return [m for m in built_matches if m is not None]


@router.get(
    "/api/v1/club/{organisme_id}/matches",
    operation_id="getClubMatches",
    tags=["Matchs & Calendriers"],
    summary="Calendrier & Matchs d'un club",
    response_description="Liste ordonnée des rencontres avec adresses et logos",
)
async def get_club_matches(
    response: Response,
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326 pour SCBA)",
        examples=[9326],
    ),
    team: str | None = Query(
        None,
        description="Filtrer par équipe (ex: 'SENIOR M1', 'U18 M1', 'ALL')",
        examples=["SENIOR M1"],
    ),
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Nombre maximal de rencontres à renvoyer (pagination)",
        examples=[50],
    ),
    offset: int = Query(
        0,
        ge=0,
        description="Décalage de pagination",
        examples=[0],
    ),
    date_from: date | None = Query(
        None,
        description="Ne garder que les rencontres à partir de cette date incluse (AAAA-MM-JJ)",
        examples=["2026-10-12"],
    ),
    date_to: date | None = Query(
        None,
        description="Ne garder que les rencontres jusqu'à cette date incluse (AAAA-MM-JJ)",
        examples=["2026-10-18"],
    ),
):
    """
    Récupère l'ensemble des rencontres officielles FFBB d'un club,
    avec détection domicile/extérieur, calcul des équipes, salles résolues avec adresse exacte et logos officiels.

    `date_from` / `date_to` restreignent la période (bornes incluses) avant la pagination.
    Sans filtre, la fenêtre par défaut va de J-14 à la fin de la saison (30 juin) et inclut
    les horaires confirmés Score'n'co, publiés avant la fenêtre glissante Meilisearch.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="date_from doit être antérieure ou égale à date_to.",
        )

    client = get_client()
    is_real_client = type(client).__name__ == "FFBBDataClient"
    if DataSourcePipeline.is_directus_disabled(client) or (
        is_real_client and waf_blocked_hosts()
    ):
        return await _get_club_matches_meilisearch(
            response,
            organisme_id,
            team=team,
            limit=limit,
            offset=offset,
            date_from=date_from,
            date_to=date_to,
        )

    try:
        org = await client.get_organisme_async(organisme_id)
        if not org:
            raise HTTPException(
                status_code=404, detail=f"Club {organisme_id} introuvable."
            )
    except HTTPException:
        raise
    except FFBBRateLimitError as e:
        raise _rate_limit_error("Erreur FFBB", exc=e, retry_after=e.retry_after) from e
    except Exception as e:
        raise _internal_error("Erreur FFBB", e) from e

    club_name = getattr(org, "nom", "") or "Club"
    logo_id = resolve_organisme_logo_id(org)
    club_logo_url = f"/api/v1/assets/{logo_id}" if logo_id else None

    fast_matches = await _try_directus_fastpath_matches(
        client,
        organisme_id,
        club_name,
        club_logo_url,
        team=team,
        date_from=date_from,
        date_to=date_to,
    )
    if fast_matches is not None:
        return _build_club_matches_response(
            response,
            organisme_id,
            club_name,
            fast_matches,
            offset=offset,
            limit=limit,
        )

    engagements = getattr(org, "engagements", []) or []
    candidate_matches = await _collect_directus_candidate_matches(
        client,
        engagements,
        organisme_id,
        club_name,
        date_from=date_from,
        date_to=date_to,
    )
    matches_list = await _build_directus_n_plus_1_match_cards(
        client,
        candidate_matches,
        organisme_id,
        club_logo_url,
        team=team,
    )

    if not matches_list and is_real_client:
        try:
            return await _get_club_matches_meilisearch(
                response,
                organisme_id,
                team=team,
                limit=limit,
                offset=offset,
                date_from=date_from,
                date_to=date_to,
            )
        except HTTPException:
            pass

    club_code = getattr(org, "code", "") or ""
    if not matches_list and club_code:
        try:
            matches_list.extend(
                _meili_hit_to_match_card(hm, club_code, club_logo_url)
                for hm in await club_rencontres_from_meilisearch(club_code)
            )
        except Exception as exc:
            logger.warning("Fallback Meilisearch rencontres échoué: %s", exc)
        if matches_list:
            # Index Meilisearch = fenêtre glissante, pas la saison complète.
            response.headers["X-FFBB-Data-Source"] = "meilisearch-window"

    matches_list = _filter_club_matches(matches_list, team, date_from, date_to)
    return _build_club_matches_response(
        response,
        organisme_id,
        club_name,
        matches_list,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/api/v1/club/{organisme_id}/teams",
    operation_id="getClubTeams",
    tags=["Clubs"],
    summary="Équipes engagées d'un club",
    response_description="Liste des équipes engagées par championnat",
)
async def get_club_teams(
    response: Response,
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326)",
        examples=[9326],
    ),
):
    """Retourne la liste des équipes engagées pour un organisme/club."""
    client = get_client()
    is_real_client = type(client).__name__ == "FFBBDataClient"
    directus_disabled = DataSourcePipeline.is_directus_disabled(client)

    async def _teams_from_meilisearch() -> dict[str, Any] | None:
        from ...helpers.meilisearch_fallback import organisme_from_meilisearch

        org_hit = await organisme_from_meilisearch(organisme_id)
        if not org_hit:
            return None
        teams = []
        for eng in org_hit.get("engagements") or []:
            comp = eng.get("idCompetition") or {}
            poule = eng.get("idPoule") or {}
            teams.append(
                {
                    "engagement_id": str(eng.get("id") or ""),
                    "team_number": str(eng.get("numeroEquipe") or "1"),
                    "competition": (
                        str(comp.get("nom") or "") if isinstance(comp, dict) else ""
                    ),
                    "competition_id": (
                        str(comp.get("id") or "") if isinstance(comp, dict) else ""
                    ),
                    "poule_id": (
                        str(poule.get("id") or "")
                        if isinstance(poule, dict)
                        else str(poule or "")
                    ),
                }
            )
        try:
            discovered = await discover_sportsregions_club_phase_teams(
                str(org_hit.get("nom", "") or ""), teams
            )
            known_pids = {str(t.get("poule_id") or "") for t in teams}
            for item in discovered:
                pid = str(item.get("poule_id") or "")
                if pid and pid not in known_pids:
                    teams.append(item)
                    known_pids.add(pid)
        except Exception as e:
            logger.debug(
                "Découverte phases SportsRegions get_club_teams %d: %s",
                int(organisme_id),
                e,
            )
        return {
            "organisme_id": organisme_id,
            "nom": org_hit.get("nom", ""),
            "teams": teams,
            "count": len(teams),
        }

    async def _load() -> tuple[dict[str, Any], dict[str, str]]:
        if directus_disabled:
            try:
                meili_res = await _teams_from_meilisearch()
            except Exception as e:
                raise _internal_error(
                    "Erreur interne lors de la récupération des équipes", e
                ) from e
            if meili_res is None:
                raise HTTPException(
                    status_code=404,
                    detail="Club introuvable.",
                    headers={"Cache-Control": NOT_FOUND_CACHE_CONTROL},
                )
            return meili_res, {"Cache-Control": TEAMS_CACHE_CONTROL}

        # Directus-first (via Cloudflare Worker) pour récupérer les engagements
        # frais (ex: nouvelles phases jeunes pas encore réindexées dans Meilisearch),
        # avec repli automatique Meilisearch en cas de cooldown 429 ou d'erreur.
        if is_real_client:
            cooldown = get_directus_rate_limiter().cooldown_remaining()
            if cooldown > 0:
                try:
                    fallback = await _teams_from_meilisearch()
                except Exception:
                    fallback = None
                if fallback is not None:
                    return fallback, {
                        "Cache-Control": DEGRADED_CACHE_CONTROL,
                        "X-FFBB-Data-Source": "meilisearch-fallback",
                    }
                raise _rate_limit_error(
                    "Erreur interne lors de la récupération des équipes",
                    retry_after=cooldown,
                )

        try:
            org = await asyncio.wait_for(
                client.get_organisme_async(organisme_id), timeout=5.0
            )
            if not org:
                raise HTTPException(
                    status_code=404,
                    detail="Club introuvable.",
                    headers={"Cache-Control": NOT_FOUND_CACHE_CONTROL},
                )
        except HTTPException:
            raise
        except FFBBRateLimitError as e:
            if is_real_client:
                try:
                    fallback = await _teams_from_meilisearch()
                except Exception:
                    fallback = None
                if fallback is not None:
                    return fallback, {
                        "Cache-Control": DEGRADED_CACHE_CONTROL,
                        "X-FFBB-Data-Source": "meilisearch-fallback",
                    }
            raise _rate_limit_error(
                "Erreur interne lors de la récupération des équipes",
                exc=e,
                retry_after=e.retry_after,
            ) from e
        except Exception as e:
            if is_real_client:
                try:
                    fallback = await _teams_from_meilisearch()
                except Exception:
                    fallback = None
                if fallback is not None:
                    return fallback, {
                        "Cache-Control": DEGRADED_CACHE_CONTROL,
                        "X-FFBB-Data-Source": "meilisearch-fallback",
                    }
            raise _internal_error(
                "Erreur interne lors de la récupération des équipes", e
            ) from e

        engagements = getattr(org, "engagements", []) or []
        teams = []
        for eng in engagements:
            comp = getattr(eng, "idCompetition", None)
            poule = getattr(eng, "idPoule", None)
            teams.append(
                {
                    "engagement_id": str(getattr(eng, "id", "")),
                    "team_number": getattr(eng, "numeroEquipe", "") or "1",
                    "competition": getattr(comp, "nom", "") if comp else "",
                    "competition_id": str(getattr(comp, "id", "")) if comp else "",
                    "poule_id": (
                        str(getattr(poule, "id", "")) if poule else str(poule or "")
                    ),
                }
            )

        return (
            {
                "organisme_id": organisme_id,
                "nom": getattr(org, "nom", ""),
                "teams": teams,
                "count": len(teams),
            },
            {"Cache-Control": TEAMS_CACHE_CONTROL},
        )

    payload, headers = await _club_teams_cache.get_or_load(
        (id(client), directus_disabled, organisme_id),
        _load,
        should_cache=lambda pair: (
            pair[1].get("Cache-Control") != DEGRADED_CACHE_CONTROL
        ),
    )
    for k, v in headers.items():
        response.headers[k] = v
    return payload


def _apply_organisme_logo_fallback(result: Any) -> Any:
    """Injecte le logo local data/logos si l'organisme (dict, dataclass ou modèle) n'en possède pas."""
    if result is None:
        return None
    if isinstance(result, dict):
        if result.get("logo"):
            return result
        fallback_logo_id = resolve_organisme_logo_id(result)
        if fallback_logo_id:
            updated = dict(result)
            updated["logo"] = {"id": fallback_logo_id}
            return updated
        return result
    if getattr(result, "logo", None):
        return result
    fallback_logo_id = resolve_organisme_logo_id(result)
    if not fallback_logo_id:
        return result
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        logo_cls = getattr(type(result), "LogoModel", None)
        logo_value: Any = (
            logo_cls(id=fallback_logo_id, gradient_color="")
            if logo_cls is not None
            else {"id": fallback_logo_id}
        )
        return dataclasses.replace(result, logo=logo_value)
    model_copy = getattr(result, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"logo": {"id": fallback_logo_id}})
    copied = copy.copy(result)
    setattr(copied, "logo", {"id": fallback_logo_id})
    return copied


@router.get(
    "/api/v1/club/{organisme_id}",
    operation_id="getClubDetails",
    tags=["Clubs"],
    summary="Fiche détaillée d'un club",
    response_description="Informations administratives, contacts et salle",
)
async def get_club_details(
    response: Response,
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326)",
        examples=[9326],
    ),
):
    """Retourne les informations détaillées d'un club (nom, contacts, adresse, engagements)."""
    client = get_client()
    result = await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=lambda: organisme_from_meilisearch(organisme_id),
        directus_fn=lambda: client.get_organisme_async(organisme_id),
        not_found_detail="Club introuvable.",
        error_context="Erreur interne lors de la récupération du club",
        cache_control=TEAMS_CACHE_CONTROL,
        response=response,
    )
    return _apply_organisme_logo_fallback(result)
