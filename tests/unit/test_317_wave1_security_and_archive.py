"""Unit tests for Wave 1 security, escaping, bounded caches, and archive indexing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ffbb_data_client.clients.meilisearch_ffbb_client import MeilisearchFFBBClient
from ffbb_data_client.helpers import poule_archive, scorenco_fallback
from ffbb_data_client.helpers.meilisearch_fallback import (
    clear_rencontres_cache,
    rencontre_from_meilisearch,
)
from ffbb_data_client.utils.input_validation import escape_meilisearch_value


def test_escape_meilisearch_value():
    assert escape_meilisearch_value("Lyon") == "Lyon"
    assert escape_meilisearch_value('Lyon" OR id = "1') == 'Lyon\\" OR id = \\"1'
    assert escape_meilisearch_value('a\\b"c') == 'a\\\\b\\"c'


def test_meilisearch_ffbb_client_escapes_city_and_engagement_filters():
    client = MeilisearchFFBBClient(bearer_token="test-token-1234567890")
    with patch.object(client, "search_organismes", return_value=None) as mock_org:
        client.search_organismes_by_city('Paris" OR "1"="1')
        mock_org.assert_called_once()
        _, kwargs = mock_org.call_args
        assert kwargs["filter"] == ['commune = "Paris\\" OR \\"1\\"=\\"1"']

    with patch.object(client, "search_engagements", return_value=None) as mock_eng:
        client.search_engagements_filtered(
            45.77,
            3.08,
            sexes=['M" OR "1"="1'],
            niveau_codes=['NM1\\test"'],
        )
        mock_eng.assert_called_once()
        _, kwargs = mock_eng.call_args
        assert 'sexe = "M\\" OR \\"1\\"=\\"1"' in kwargs["filter"]
        assert 'niveau.code = "NM1\\\\test\\""' in kwargs["filter"]


def test_poule_archive_blake2b_skip_and_rencontre_index(tmp_path, monkeypatch):
    db_file = tmp_path / "archive_test.db"
    monkeypatch.setenv("FFBB_ARCHIVE_DB_PATH", str(db_file))
    poule_archive.close_archive()

    try:
        rencontres = [
            {
                "id": "20000009990001",
                "numeroJournee": "1",
                "nomEquipe1": "SCBA",
                "nomEquipe2": "JAV",
                "competitionId": "200000001",
                "joue": 0,
                "resultatEquipe1": "",
                "resultatEquipe2": "",
            }
        ]
        written1 = poule_archive.archive_rencontres("129759", rencontres)
        assert written1 == 1

        # Identical payload should be skipped via blake2b hash
        written2 = poule_archive.archive_rencontres("129759", rencontres)
        assert written2 == 0

        # Indexed lookup via rencontre_index
        found = poule_archive.load_archived_rencontre_by_id("20000009990001")
        assert found is not None
        assert found["idPoule"] == "129759"
        assert found["nomEquipe1"] == "SCBA"

        # Score update should trigger a write
        updated = [
            dict(rencontres[0], joue=1, resultatEquipe1="78", resultatEquipe2="70")
        ]
        written3 = poule_archive.archive_rencontres("129759", updated)
        assert written3 == 1
        found_updated = poule_archive.load_archived_rencontre_by_id("20000009990001")
        assert found_updated is not None
        assert found_updated["resultatEquipe1"] == "78"
    finally:
        poule_archive.close_archive()


@pytest.mark.asyncio
async def test_rencontre_from_meilisearch_checks_archive_before_partition_scan():
    clear_rencontres_cache()
    archived_doc = {"id": "20000009990001", "nomEquipe1": "SCBA"}
    with (
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.load_archived_rencontre_by_id",
            return_value=archived_doc,
        ) as mock_archive,
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback._get_rencontres_meta_index",
            AsyncMock(side_effect=AssertionError("Should not scan 11 partitions")),
        ),
    ):
        res = await rencontre_from_meilisearch("20000009990001")
        assert res == archived_doc
        mock_archive.assert_called_once_with("20000009990001")


def test_scorenco_bounded_lru_cache_eviction():
    cache = scorenco_fallback._BoundedLRUCache[str, int](maxsize=2)
    cache["a"] = 1
    cache["b"] = 2
    assert cache.get("a") == 1  # refreshes 'a'
    cache["c"] = 3  # evicts 'b'
    assert "b" not in cache
    assert cache.get("a") == 1
    assert cache.get("c") == 3
    assert len(cache) == 2


@pytest.mark.asyncio
async def test_scorenco_aclose_closes_shared_client():
    mock_client = MagicMock()
    mock_client.is_closed = False
    mock_client.aclose = AsyncMock()
    scorenco_fallback._CLIENT = mock_client
    await scorenco_fallback.aclose()
    mock_client.aclose.assert_awaited_once()
    assert scorenco_fallback._CLIENT is None
