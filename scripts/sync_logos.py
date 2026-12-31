#!/usr/bin/env python3
"""Synchronise les logos officiels des clubs et adversaires dans data/logos/.

Usage:
    uv run python scripts/sync_logos.py
    uv run python scripts/sync_logos.py --clubs ARA0063074 ARA0063029
    uv run python scripts/sync_logos.py --proxy http://127.0.0.1:8888
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any

import httpx

MAX_RPS = float(os.getenv("FFBB_LOGOS_MAX_RPS", "3.0"))
MAX_RETRY_AFTER_SECONDS = float(os.getenv("FFBB_LOGOS_MAX_RETRY_AFTER", "30.0"))
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 2.0

ROOT_DIR = Path(__file__).resolve().parent.parent
LOGOS_DIR = ROOT_DIR / "data" / "logos"
DEFAULT_HOOPS63_LOGOS_DIR = ROOT_DIR.parent / "hoops63-workflow" / "assets" / "logos"

MEILISEARCH_URL = (
    os.getenv("MEILISEARCH_URL") or "https://meilisearch-prod.ffbb.app"
).rstrip("/")
MEILISEARCH_TOKEN = (
    os.getenv("MEILISEARCH_BEARER_TOKEN")
    or "98f07e4d3869853c218a0f65edce2ae56cc670728d9bcb8b035a5107ce1b55dc"
)
DIRECTUS_BASE_URL = (os.getenv("API_FFBB_BASE_URL") or "https://api.ffbb.com").rstrip(
    "/"
)

DEFAULT_CLUB_CODES = ("ARA0063074", "ARA0063029", "ARA0063062")
# 12 départements de la ligue Auvergne-Rhône-Alpes (codes FFBB ARA0001..ARA0074)
REGION_DEPTS: dict[str, tuple[str, ...]] = {
    "ARA": ("01", "03", "07", "15", "26", "38", "42", "43", "63", "69", "73", "74"),
}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Mapping explicite slug local (hoops63-workflow) -> UUID Directus si le nom diffère
KNOWN_LOCAL_ALIASES: dict[str, str] = {
    "7c41db49-46b9-4a67-a443-8485ceb43955": "bc_lempdes-badge.webp",
}


def detect_image_ext(data: bytes) -> str | None:
    """Retourne l'extension réelle d'après les magic bytes, ou None si invalide (ex: HTML 403)."""
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data.lstrip().startswith((b"<svg", b"<?xml")):
        return ".svg"
    return None


def fetch_needed_logos(club_codes: list[str]) -> dict[str, str]:
    """Interroge Meilisearch pour collecter tous les UUIDs de logos (clubs + adversaires)."""
    headers = {
        "Authorization": f"Bearer {MEILISEARCH_TOKEN}",
        "Content-Type": "application/json",
    }
    needed: dict[str, str] = {}
    with httpx.Client(timeout=15.0) as client:
        for code in club_codes:
            resp = client.post(
                f"{MEILISEARCH_URL}/indexes/ffbbserver_rencontres/search",
                headers=headers,
                json={
                    "q": "",
                    "filter": (
                        f'idOrganismeEquipe1.code = "{code}" '
                        f'OR idOrganismeEquipe2.code = "{code}"'
                    ),
                    "limit": 500,
                    "attributesToRetrieve": [
                        "idOrganismeEquipe1.logo",
                        "idOrganismeEquipe2.logo",
                        "nomEquipe1",
                        "nomEquipe2",
                    ],
                },
            )
            resp.raise_for_status()
            for hit in resp.json().get("hits", []):
                for side, team_key in (
                    ("idOrganismeEquipe1", "nomEquipe1"),
                    ("idOrganismeEquipe2", "nomEquipe2"),
                ):
                    org: Any = hit.get(side)
                    if not isinstance(org, dict):
                        continue
                    logo = org.get("logo")
                    lid = (
                        logo.get("id")
                        if isinstance(logo, dict)
                        else (logo if isinstance(logo, str) else None)
                    )
                    if not lid:
                        continue
                    clean_id = str(lid).strip().lower()
                    if UUID_RE.match(clean_id) and clean_id not in needed:
                        team_name = (
                            str(hit.get(team_key) or "?").split(" - ")[0].strip()
                        )
                        needed[clean_id] = team_name
    return needed


def fetch_region_logos(region_prefix: str) -> dict[str, str]:
    """Interroge Meilisearch ffbbserver_organismes pour tous les clubs d'une région (ex: ARA)."""
    headers = {
        "Authorization": f"Bearer {MEILISEARCH_TOKEN}",
        "Content-Type": "application/json",
    }
    prefix = region_prefix.upper().strip()
    depts = REGION_DEPTS.get(prefix, ("",))
    queries = [f"{prefix}00{d}" if d else prefix for d in depts]
    needed: dict[str, str] = {}

    with httpx.Client(timeout=15.0) as client:
        for q_str in queries:
            resp = client.post(
                f"{MEILISEARCH_URL}/indexes/ffbbserver_organismes/search",
                headers=headers,
                json={
                    "q": q_str,
                    "attributesToSearchOn": ["code"],
                    "limit": 1000,
                    "attributesToRetrieve": ["id", "nom", "code", "logo"],
                },
            )
            resp.raise_for_status()
            for hit in resp.json().get("hits", []):
                code = str(hit.get("code") or "")
                if not code.startswith(prefix):
                    continue
                logo = hit.get("logo")
                lid = (
                    logo.get("id")
                    if isinstance(logo, dict)
                    else (logo if isinstance(logo, str) else None)
                )
                if not lid:
                    continue
                clean_id = str(lid).strip().lower()
                if UUID_RE.match(clean_id) and clean_id not in needed:
                    needed[clean_id] = str(hit.get("nom") or "?").strip()
    return needed


def fetch_national_catalog() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Interroge Meilisearch ffbbserver_organismes pour tous les organismes de France.

    Retourne (needed_by_uuid, by_org_id, by_code) en une seule passe.
    """
    headers = {
        "Authorization": f"Bearer {MEILISEARCH_TOKEN}",
        "Content-Type": "application/json",
    }
    needed: dict[str, str] = {}
    by_org_id: dict[str, str] = {}
    by_code: dict[str, str] = {}

    def _collect(hits: list[dict[str, Any]]) -> None:
        for hit in hits:
            logo = hit.get("logo")
            lid = (
                logo.get("id")
                if isinstance(logo, dict)
                else (logo if isinstance(logo, str) else None)
            )
            if not lid:
                continue
            clean_id = str(lid).strip().lower()
            if not UUID_RE.match(clean_id):
                continue
            if clean_id not in needed:
                needed[clean_id] = str(hit.get("nom") or "?").strip()
            oid = str(hit.get("id") or "").strip()
            if oid and oid not in by_org_id:
                by_org_id[oid] = clean_id
            code = str(hit.get("code") or "").strip().upper()
            if code and code not in by_code:
                by_code[code] = clean_id

    with httpx.Client(timeout=20.0) as client:
        facet_resp = client.post(
            f"{MEILISEARCH_URL}/indexes/ffbbserver_organismes/search",
            headers=headers,
            json={"q": "", "limit": 0, "facets": ["commune.departement"]},
        )
        facet_resp.raise_for_status()
        depts = sorted(
            (facet_resp.json().get("facetDistribution") or {})
            .get("commune.departement", {})
            .keys()
        )
        for i in range(0, len(depts), 20):
            chunk = depts[i : i + 20]
            flt = " OR ".join(f'commune.departement = "{d}"' for d in chunk)
            resp = client.post(
                f"{MEILISEARCH_URL}/indexes/ffbbserver_organismes/search",
                headers=headers,
                json={
                    "q": "",
                    "filter": flt,
                    "limit": 5000,
                    "attributesToRetrieve": ["id", "nom", "code", "logo"],
                },
            )
            resp.raise_for_status()
            _collect(resp.json().get("hits", []))

        # Complément ligues / comités / fédération pouvant ne pas avoir commune.departement
        resp_inst = client.post(
            f"{MEILISEARCH_URL}/indexes/ffbbserver_organismes/search",
            headers=headers,
            json={
                "q": "",
                "filter": 'type != "Groupement"',
                "limit": 1000,
                "attributesToRetrieve": ["id", "nom", "code", "logo"],
            },
        )
        resp_inst.raise_for_status()
        _collect(resp_inst.json().get("hits", []))

    try:
        from ffbb_data_client.helpers.meilisearch_fallback import (
            LOCAL_ORGANISME_LOGO_FALLBACKS,
        )

        for key, fallback_uuid in LOCAL_ORGANISME_LOGO_FALLBACKS.items():
            clean_uuid = fallback_uuid.strip().lower()
            if not UUID_RE.match(clean_uuid):
                continue
            if key.isdigit():
                by_org_id.setdefault(key, clean_uuid)
            else:
                by_code.setdefault(key.strip().upper(), clean_uuid)
    except Exception as exc:
        print(
            f"  [WARN]       Fallback logos locaux indisponible: {exc}",
            file=sys.stderr,
        )

    return needed, by_org_id, by_code


def fetch_national_logos() -> dict[str, str]:
    """Interroge Meilisearch ffbbserver_organismes pour tous les organismes de France."""
    needed, _, _ = fetch_national_catalog()
    return needed


def write_logo_index(
    index_path: Path,
    by_org_id: dict[str, str],
    by_code: dict[str, str],
) -> None:
    """Écrit atomiquement index.json (by_org_id & by_code -> uuid)."""
    index_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "by_org_id": dict(sorted(by_org_id.items())),
        "by_code": dict(sorted(by_code.items())),
    }
    tmp_path = index_path.parent / f".{index_path.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(index_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def validate_raster_image(data: bytes) -> bool:
    """Vérifie qu'une image raster se décode entièrement (rejette les flux corrompus)."""
    try:
        from PIL import Image
    except ImportError:
        return True
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            width, height = img.size
            return width > 0 and height > 0
    except Exception:
        return False


def convert_to_webp(
    data: bytes, max_size: int = 256, quality: int = 80
) -> bytes | None:
    """Convertit une image raster en WebP borné à max_size×max_size (préserve la transparence)."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA")
            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=quality, method=4)
            encoded = out.getvalue()
            if not validate_raster_image(encoded):
                return None
            return encoded
    except Exception:
        return None


def existing_logo_uuids(logos_dir: Path) -> set[str]:
    if not logos_dir.exists():
        return set()
    return {
        p.stem.lower()
        for p in logos_dir.iterdir()
        if p.is_file() and UUID_RE.match(p.stem.lower())
    }


def try_import_local(uuid: str, local_dir: Path | None, dest_dir: Path) -> Path | None:
    if not local_dir or not local_dir.exists():
        return None
    filename = KNOWN_LOCAL_ALIASES.get(uuid)
    if not filename:
        return None
    src = local_dir / filename
    if not src.is_file():
        return None
    ext = detect_image_ext(src.read_bytes())
    if not ext:
        return None
    dest = dest_dir / f"{uuid}{ext}"
    shutil.copy2(src, dest)
    return dest


def _is_waf_block(resp: httpx.Response) -> bool:
    if resp.status_code != 403:
        return False
    content_type = (resp.headers.get("content-type") or "").lower()
    if "text/html" in content_type:
        return True
    try:
        body = resp.text.strip().lower()
    except Exception:
        return False
    return (
        "bunnycdn" in body or body.startswith("<!doctype") or body.startswith("<html")
    )


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return max(0.0, dt.timestamp() - time())
    except (TypeError, ValueError):
        return None


def _download_once(
    client: httpx.Client,
    uuid: str,
    dest_dir: Path,
    *,
    as_webp: bool = False,
) -> tuple[bool, int | str, float | None, bool]:
    base_url = (os.getenv("API_FFBB_BASE_URL") or DIRECTUS_BASE_URL).rstrip("/")
    url = f"{base_url}/assets/{uuid}"
    headers = {
        "User-Agent": "FFBB/2.4.1 (Linux; U; Android 14; com.ffbb.ffbb; Build/2412)",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    proxy_secret = os.getenv("FFBB_DIRECTUS_PROXY_SECRET", "").strip()
    if proxy_secret:
        headers["X-FFBB-Proxy-Secret"] = proxy_secret
    try:
        resp = client.get(url, headers=headers)
        if resp.status_code != 200:
            retry_after = (
                _parse_retry_after(resp.headers.get("retry-after"))
                if resp.status_code == 429
                else None
            )
            return False, resp.status_code, retry_after, _is_waf_block(resp)
        ext = detect_image_ext(resp.content)
        if not ext:
            return (
                False,
                f"invalid_body({resp.headers.get('content-type', '?')})",
                None,
                False,
            )
        payload = resp.content
        if ext != ".svg" and not validate_raster_image(payload):
            return False, "corrupt_image", None, False
        if as_webp and ext != ".svg":
            converted = convert_to_webp(payload)
            if converted is not None:
                payload = converted
                ext = ".webp"
        dest = dest_dir / f"{uuid}{ext}"
        dest.write_bytes(payload)
        return True, len(payload), None, False
    except Exception as exc:
        return False, type(exc).__name__, None, False


def try_download_directus(
    client: httpx.Client,
    uuid: str,
    dest_dir: Path,
    *,
    as_webp: bool = False,
) -> tuple[bool, int | str]:
    ok, info, _, _ = _download_once(client, uuid, dest_dir, as_webp=as_webp)
    return ok, info


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync FFBB club logos into data/logos/ or a custom directory"
    )
    parser.add_argument(
        "--clubs",
        nargs="+",
        default=list(DEFAULT_CLUB_CODES),
        help="Codes clubs FFBB à scanner dans Meilisearch",
    )
    parser.add_argument(
        "--region",
        default=None,
        help="Préfixe ligue FFBB à synchroniser intégralement (ex: ARA pour Auvergne-Rhône-Alpes)",
    )
    parser.add_argument(
        "--national",
        action="store_true",
        help="Synchroniser tous les logos officiels FFBB de France (105 départements)",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=LOGOS_DIR,
        help="Répertoire de destination des logos (défaut: data/logos/)",
    )
    parser.add_argument(
        "--webp",
        action="store_true",
        help="Convertir les logos raster en WebP 256x256 (requiert Pillow)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Nombre de threads parallèles de téléchargement (défaut: 1)",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Supprimer dans --dest les UUIDs absents de Meilisearch",
    )
    parser.add_argument(
        "--proxy",
        default=os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None,
        help="Proxy HTTP/SOCKS5 optionnel pour contourner le WAF BunnyCDN",
    )
    parser.add_argument(
        "--local-dir",
        type=Path,
        default=DEFAULT_HOOPS63_LOGOS_DIR,
        help="Répertoire local de logos existants (fallback)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Lister les logos manquants sans écrire sur disque",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-télécharger même les logos déjà présents dans --dest",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Retourner 0 même si certains logos restent bloqués en 403",
    )
    parser.add_argument(
        "--index-out",
        type=Path,
        default=None,
        help="Chemin de sortie pour l'index club->UUID (index.json) en mode --national",
    )
    args = parser.parse_args()

    dest_dir: Path = args.dest
    dest_dir.mkdir(parents=True, exist_ok=True)
    by_org_id: dict[str, str] = {}
    by_code: dict[str, str] = {}
    if args.national:
        if args.index_out is not None:
            needed, by_org_id, by_code = fetch_national_catalog()
            if not args.dry_run:
                write_logo_index(args.index_out, by_org_id, by_code)
                print(
                    f"Index clubs->logos écrit: {args.index_out} "
                    f"({len(by_org_id)} IDs, {len(by_code)} codes)"
                )
        else:
            needed = fetch_national_logos()
    elif args.region:
        needed = fetch_region_logos(args.region)
    else:
        needed = fetch_needed_logos(args.clubs)

    present = existing_logo_uuids(dest_dir)
    missing = (
        needed if args.force else {k: v for k, v in needed.items() if k not in present}
    )

    print(
        f"Logos nécessaires: {len(needed)} | Déjà présents: {len(present & set(needed))} | À traiter: {len(missing)}"
    )

    if args.prune and not args.dry_run:
        pruned = 0
        for p in list(dest_dir.iterdir()):
            if (
                p.is_file()
                and UUID_RE.match(p.stem.lower())
                and p.stem.lower() not in needed
            ):
                p.unlink(missing_ok=True)
                pruned += 1
        if pruned:
            print(f"Purgé: {pruned} logo(s) orphelin(s).")

    if not missing:
        print(f"Tous les logos sont déjà présents dans {dest_dir}.")
        return 0

    if args.dry_run:
        for uuid, club in sorted(missing.items(), key=lambda x: x[1]):
            print(f"  [MISSING] {uuid} ({club})")
        return 0

    imported = 0
    downloaded = 0
    blocked: list[tuple[str, str, int | str]] = []
    workers = max(1, min(args.workers, 16))
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    min_interval = 1.0 / max(0.1, MAX_RPS)
    last_request_at: float | None = None
    aborted_reason: str | None = None

    with httpx.Client(
        timeout=15.0, proxy=args.proxy, follow_redirects=True, limits=limits
    ) as client:
        to_download: list[tuple[str, str]] = []
        for uuid, club in sorted(missing.items(), key=lambda x: x[1]):
            local_path = try_import_local(uuid, args.local_dir, dest_dir)
            if local_path is not None:
                print(f"  [LOCAL]      {uuid} ({club}) -> {local_path.name}")
                imported += 1
            else:
                to_download.append((uuid, club))

        if workers > 1 and to_download:
            print(
                f"Cadence bornée à {MAX_RPS:.1f} req/s en mode séquentiel (--workers {workers} plafonné à 1)."
            )

        for uuid, club in to_download:
            if last_request_at is not None:
                remaining = min_interval - (monotonic() - last_request_at)
                if remaining > 0:
                    sleep(remaining)
            last_request_at = monotonic()

            ok, info, retry_after, is_waf = _download_once(
                client, uuid, dest_dir, as_webp=args.webp
            )
            if ok:
                print(f"  [DOWNLOADED] {uuid} ({club}) ({info} bytes)")
                downloaded += 1
                continue

            if is_waf:
                print(f"  [ABORT WAF]  {uuid} ({club}) -> {info}")
                blocked.append((uuid, club, info))
                aborted_reason = "refus BunnyCDN WAF (403 HTML)"
                break

            if info == 429:
                wait_seconds = (
                    retry_after
                    if retry_after is not None
                    else DEFAULT_RATE_LIMIT_WAIT_SECONDS
                )
                if wait_seconds > MAX_RETRY_AFTER_SECONDS:
                    print(
                        f"  [ABORT 429]  {uuid} ({club}) -> Retry-After {wait_seconds:.1f}s > {MAX_RETRY_AFTER_SECONDS:.1f}s"
                    )
                    blocked.append((uuid, club, info))
                    aborted_reason = f"429 Retry-After trop long ({wait_seconds:.1f}s)"
                    break

                sleep(wait_seconds)
                last_request_at = monotonic()
                ok, info, _, is_waf = _download_once(
                    client, uuid, dest_dir, as_webp=args.webp
                )
                if ok:
                    print(f"  [DOWNLOADED] {uuid} ({club}) ({info} bytes)")
                    downloaded += 1
                    continue

                blocked.append((uuid, club, info))
                if is_waf or info == 429:
                    print(f"  [ABORT 429]  {uuid} ({club}) -> {info} après attente")
                    aborted_reason = (
                        "refus BunnyCDN WAF après 429"
                        if is_waf
                        else "429 répété après attente Retry-After"
                    )
                    break
                print(f"  [BLOCKED]    {uuid} ({club}) -> {info}")
                continue

            print(f"  [BLOCKED]    {uuid} ({club}) -> {info}")
            blocked.append((uuid, club, info))

    print(
        f"\nRésumé: {imported} importé(s) localement, {downloaded} téléchargé(s), {len(blocked)} bloqué(s)."
    )
    if aborted_reason:
        print(
            f"Arrêt anticipé du lot ({aborted_reason}) : le dernier pack publié est préservé."
        )
        return 3
    if blocked:
        print(
            "Astuce: relancez avec un VPN hors-FR ou `--proxy <http/socks5>` si BunnyCDN WAF renvoie 403."
        )
        return 0 if args.allow_partial else 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
