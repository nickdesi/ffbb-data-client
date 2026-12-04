"""Archive SQLite persistante des rencontres FFBB (historique J1..Jn toute France)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_ARCHIVE_PATH = "/app/data/archive/poule_archive.db"
_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None
_CONN_PATH: str | None = None


def _norm_team(name: str) -> str:
    return " ".join(str(name or "").upper().split())


def _resolve_db_path() -> str | None:
    if os.getenv("FFBB_ENABLE_ARCHIVE", "1").lower() in ("0", "false", "no"):
        return None
    configured = os.getenv("FFBB_ARCHIVE_DB_PATH", "").strip()
    if configured:
        return configured
    # Évite toute écriture disque involontaire pendant pytest si non configuré.
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    return _DEFAULT_ARCHIVE_PATH


def _get_connection() -> sqlite3.Connection | None:
    global _CONN, _CONN_PATH
    db_path = _resolve_db_path()
    if not db_path:
        return None
    if _CONN is not None and _CONN_PATH == db_path:
        return _CONN

    if _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            logger.debug(
                "Fermeture de l'ancienne connexion SQLite d'archive impossible.",
                exc_info=True,
            )
        _CONN = None
        _CONN_PATH = None

    try:
        path_obj = Path(db_path)
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path_obj), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS poule_rencontres (
                poule_id TEXT NOT NULL,
                journee TEXT NOT NULL,
                team1_norm TEXT NOT NULL,
                team2_norm TEXT NOT NULL,
                competition_id TEXT NOT NULL DEFAULT '',
                joue INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (poule_id, journee, team1_norm, team2_norm)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_poule_rencontres_poule ON poule_rencontres(poule_id)"
        )
        conn.commit()
    except Exception:
        logger.debug(
            "Initialisation de l'archive SQLite des poules impossible.", exc_info=True
        )
        return None

    _CONN = conn
    _CONN_PATH = db_path
    return conn


def close_archive() -> None:
    """Ferme proprement la connexion SQLite d'archive."""
    global _CONN, _CONN_PATH
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                logger.debug(
                    "Fermeture de la connexion SQLite d'archive impossible.",
                    exc_info=True,
                )
            _CONN = None
            _CONN_PATH = None


def _merge_payload(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> dict[str, Any]:
    """Fusionne deux versions d'une rencontre sans jamais faire régresser un score joué."""
    merged = dict(existing)
    existing_played = int(existing.get("joue") or 0) == 1
    incoming_played = int(incoming.get("joue") or 0) == 1

    for key, val in incoming.items():
        if key in ("joue", "resultatEquipe1", "resultatEquipe2"):
            continue
        if val not in ("", None):
            # Ne remplace pas une vraie date ni un vrai horaire par 1970-01-01 ou T00:00:00
            if key == "date_rencontre":
                prev_dt = str(merged.get(key) or "")
                new_dt = str(val)
                if (
                    new_dt.startswith("1970-01-01")
                    and prev_dt
                    and not prev_dt.startswith("1970-01-01")
                ):
                    continue
                if (
                    len(new_dt) >= 19
                    and new_dt[11:16] == "00:00"
                    and len(prev_dt) >= 19
                    and prev_dt[:10] == new_dt[:10]
                    and prev_dt[11:16] != "00:00"
                ):
                    continue
            merged[key] = val

    if incoming_played or not existing_played:
        merged["joue"] = 1 if incoming_played else 0
        merged["resultatEquipe1"] = str(incoming.get("resultatEquipe1") or "")
        merged["resultatEquipe2"] = str(incoming.get("resultatEquipe2") or "")
    return merged


def archive_rencontres(poule_id: str, rencontres: list[dict[str, Any]]) -> int:
    """Persiste/enrichit les rencontres d'une poule dans l'archive SQLite."""
    pid = str(poule_id).strip()
    if not pid or not rencontres:
        return 0

    now = time.time()
    written = 0
    with _LOCK:
        conn = _get_connection()
        if conn is None:
            return 0
        try:
            existing_rows: dict[tuple[str, str, str], dict[str, Any]] = {}
            cur = conn.execute(
                "SELECT journee, team1_norm, team2_norm, payload_json "
                "FROM poule_rencontres WHERE poule_id = ?",
                (pid,),
            )
            for jour, t1n, t2n, raw_json in cur.fetchall():
                try:
                    existing_rows[(jour, t1n, t2n)] = json.loads(raw_json)
                except Exception:
                    continue

            upserts: list[tuple[str, str, str, str, str, int, str, float]] = []
            for m in rencontres:
                t1_norm = _norm_team(m.get("nomEquipe1") or "")
                t2_norm = _norm_team(m.get("nomEquipe2") or "")
                if not t1_norm or not t2_norm:
                    continue
                jour = str(m.get("numeroJournee") or "")
                key = (jour, t1_norm, t2_norm)
                prev = existing_rows.get(key)
                merged = _merge_payload(prev, m) if prev is not None else dict(m)
                merged["idPoule"] = pid
                existing_rows[key] = merged
                cid = str(merged.get("competitionId") or "")
                joue = 1 if int(merged.get("joue") or 0) == 1 else 0
                upserts.append(
                    (
                        pid,
                        jour,
                        t1_norm,
                        t2_norm,
                        cid,
                        joue,
                        json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
                        now,
                    )
                )

            if upserts:
                conn.executemany(
                    """
                    INSERT INTO poule_rencontres (
                        poule_id, journee, team1_norm, team2_norm,
                        competition_id, joue, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(poule_id, journee, team1_norm, team2_norm) DO UPDATE SET
                        competition_id = excluded.competition_id,
                        joue = excluded.joue,
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """,
                    upserts,
                )
                conn.commit()
                written = len(upserts)
        except Exception:
            return 0
    return written


def load_archived_rencontres(
    poule_id: str, competition_id: str = ""
) -> list[dict[str, Any]]:
    """Charge l'ensemble des rencontres archivées pour une poule."""
    pid = str(poule_id).strip()
    if not pid:
        return []

    with _LOCK:
        conn = _get_connection()
        if conn is None:
            return []
        try:
            cur = conn.execute(
                "SELECT payload_json FROM poule_rencontres WHERE poule_id = ?",
                (pid,),
            )
            rows = cur.fetchall()
        except Exception:
            return []

    items: list[dict[str, Any]] = []
    for (raw_json,) in rows:
        try:
            obj = json.loads(raw_json)
            if isinstance(obj, dict):
                if competition_id and not obj.get("competitionId"):
                    obj["competitionId"] = competition_id
                items.append(obj)
        except Exception:
            continue
    return items


def load_archived_rencontre_by_id(rencontre_id: str) -> dict[str, Any] | None:
    """Retrouve une rencontre archivée par son identifiant FFBB."""
    rid = str(rencontre_id).strip()
    if not rid:
        return None

    with _LOCK:
        conn = _get_connection()
        if conn is None:
            return None
        try:
            cur = conn.execute(
                "SELECT payload_json FROM poule_rencontres WHERE payload_json LIKE ?",
                (f'%"{rid}"%',),
            )
            rows = cur.fetchall()
        except Exception:
            return None

    for (raw_json,) in rows:
        try:
            obj = json.loads(raw_json)
            if isinstance(obj, dict) and str(obj.get("id") or "").strip() == rid:
                return obj
        except Exception:
            continue
    return None
