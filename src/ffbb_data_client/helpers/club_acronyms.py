"""Résolution des sigles de clubs (JAV, SCBA, SQBB…) à partir des noms officiels FFBB.

Meilisearch ne sait pas relier « JAV » à « JEANNE D'ARC DE VICHY ». On construit donc
un index sigle -> organismes à partir des initiales de tous les noms d'organismes.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections import defaultdict
from typing import Any

from ..config import MEILISEARCH_INDEX_ORGANISMES
from .meilisearch_fallback import meili_search_async

logger = logging.getLogger(__name__)

_INDEX_TTL_SECONDS = 24 * 3600
_MAX_RESULTS = 10
# Un mot présent dans plus d'organismes n'est pas un sigle distinctif (BASKET, CLUB…).
_MAX_TOKEN_FREQUENCY = 20
# maxTotalHits Meilisearch = 5000 : on découpe l'index en tranches plus petites.
_PARTITIONS = ("_geo.lat > 46", "_geo.lat <= 46", "_geo.lat NOT EXISTS")
_FIELDS = ["id", "nom", "nomClubPro", "engagements_noms"]

_STOPWORDS = frozenset("DE DU DES D L LA LE LES ET EN A AU AUX SUR SOUS".split())
_LEGAL_FORMS = frozenset("SA SAS SASP SAOS SEM EUSRL SARL".split())
_SPORT_WORDS = frozenset("BASKET BASKETBALL BALL BB".split())
_QUERY_RE = re.compile(r"^[A-Z0-9]{2,8}$")

_index: dict[str, list[str]] = {}
_index_built_at = 0.0
_lock = asyncio.Lock()


def _tokens(name: str) -> list[tuple[str, bool]]:
    """Mots normalisés ; un sigle pointé (« J.L. ») devient un seul mot déjà abrégé."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    out: list[tuple[str, bool]] = []
    for tok in re.split(r"[^A-Z0-9.]+", text.upper()):
        parts = [p for p in tok.split(".") if p]
        if not parts:
            continue
        if "." in tok and all(len(p) == 1 for p in parts):
            out.append(("".join(parts), True))
        else:
            out.extend((p, False) for p in parts)
    return out


def name_acronyms(name: str) -> set[str]:
    """Sigles plausibles d'un nom (avec/sans articles, forme juridique, mot « basket »)."""
    words = [w for w in _tokens(name) if w[0] not in _LEGAL_FORMS]
    variants = (
        words,
        [w for w in words if w[0] not in _STOPWORDS],
        [w for w in words if w[0] not in _STOPWORDS | _SPORT_WORDS],
    )
    acronyms = set()
    for variant in variants:
        acronym = "".join(w if abbreviated else w[0] for w, abbreviated in variant)
        if len(acronym) >= 2:
            acronyms.add(acronym)
    return acronyms


def normalize_query(term: str) -> str | None:
    """Renvoie le sigle normalisé si le terme ressemble à un sigle, sinon None."""
    compact = re.sub(r"[.\s]", "", term).upper()
    return compact if _QUERY_RE.match(compact) and not compact.isdigit() else None


def build_acronym_index(docs: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Index sigle -> ids, clubs professionnels en premier."""
    names_by_id: dict[str, list[str]] = {}
    token_ids: dict[str, set[str]] = defaultdict(set)
    for doc in docs:
        oid = str(doc.get("id") or "")
        if not oid:
            continue
        names = [doc.get("nom") or "", doc.get("nomClubPro") or ""]
        names += (doc.get("engagements_noms") or "").split("|")
        names = [n.strip() for n in names if n and n.strip()]
        names_by_id[oid] = names
        for n in names:
            for tok, _ in _tokens(n):
                if len(tok) >= 2 and not tok.isdigit():
                    token_ids[tok].add(oid)

    index: dict[str, set[str]] = defaultdict(set)
    for oid, names in names_by_id.items():
        for n in names:
            for acronym in name_acronyms(n):
                index[acronym].add(oid)
    for tok, ids in token_ids.items():
        if len(ids) <= _MAX_TOKEN_FREQUENCY:
            index[tok].update(ids)

    is_pro = {str(d.get("id")): bool(d.get("nomClubPro")) for d in docs}
    return {
        acronym: sorted(ids, key=lambda i: (not is_pro.get(i), len(i), i))
        for acronym, ids in index.items()
    }


async def _load_docs() -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for flt in _PARTITIONS:
        docs += await meili_search_async(
            MEILISEARCH_INDEX_ORGANISMES,
            {"q": "", "filter": flt, "limit": 5000, "attributesToRetrieve": _FIELDS},
        )
    return docs


async def _get_index() -> dict[str, list[str]]:
    global _index, _index_built_at
    if _index and time.monotonic() - _index_built_at < _INDEX_TTL_SECONDS:
        return _index
    async with _lock:
        if _index and time.monotonic() - _index_built_at < _INDEX_TTL_SECONDS:
            return _index
        try:
            docs = await _load_docs()
        except Exception as e:  # la recherche texte reste disponible sans l'index
            logger.warning("Index des sigles indisponible: %s", e)
            return _index
        if docs:
            _index = build_acronym_index(docs)
            _index_built_at = time.monotonic()
    return _index


async def _organisme_hit(oid: str) -> dict[str, Any] | None:
    hits = await meili_search_async(
        MEILISEARCH_INDEX_ORGANISMES,
        {"q": f'"{oid}"', "attributesToSearchOn": ["id"], "limit": 5},
    )
    return next((h for h in hits if str(h.get("id")) == oid), None)


async def resolve_club_acronym(term: str) -> list[dict[str, Any]]:
    """Documents Meilisearch bruts des organismes correspondant au sigle."""
    acronym = normalize_query(term)
    if not acronym:
        return []
    ids = (await _get_index()).get(acronym, [])[:_MAX_RESULTS]
    if not ids:
        return []
    hits = await asyncio.gather(
        *(_organisme_hit(i) for i in ids), return_exceptions=True
    )
    return [h for h in hits if isinstance(h, dict)]
