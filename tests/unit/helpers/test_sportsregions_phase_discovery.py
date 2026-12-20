"""Tests unitaires pour la découverte des phases ultérieures via SportsRegions."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from ffbb_data_client.helpers import meilisearch_fallback as mf

SAMPLE_COMP_HTML = """
<div class="niveau-competition-ffbb">
  <div class="fw-semibold mb-2">Phase 2</div>
  <div class="d-flex flex-wrap gap-2">
    <a href="https://www.gerzatbasket.com/ffbb/poules/200000003062694" title="DMU13 - Phase 2 - Poule HAUTE 1">Poule HAUTE 1</a>
  </div>
</div>
<div class="niveau-competition-ffbb">
  <div class="fw-semibold mb-2">Phase 3</div>
  <div class="d-flex flex-wrap gap-2">
    <a href="https://www.gerzatbasket.com/ffbb/poules/200000003069992" title="DMU13 - Phase 3 - Poule D1 A">Poule D1 A</a>
    <a href="https://www.gerzatbasket.com/ffbb/poules/200000003069993" title="DMU13 - Phase 3 - Poule D1 B">Poule D1 B</a>
  </div>
</div>
"""


def test_parse_sportsregions_competition_phases() -> None:
    parsed = mf._parse_sportsregions_competition_phases(SAMPLE_COMP_HTML)
    assert parsed == [
        (2, "200000003062694", "Poule HAUTE 1"),
        (3, "200000003069992", "Poule D1 A"),
        (3, "200000003069993", "Poule D1 B"),
    ]


def test_match_sr_team_number() -> None:
    assert mf._match_sr_team_number("GERZAT BASKET", "GERZAT BASKET") == "1"
    assert (
        mf._match_sr_team_number(
            "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "STADE CLERMONTOIS BASKET AUVERGNE",
        )
        == "2"
    )
    assert (
        mf._match_sr_team_number(
            "CLERMONT BASKET - 2", "STADE CLERMONTOIS BASKET AUVERGNE"
        )
        is None
    )
    assert mf._match_sr_team_number("GERZAT BASKET CLUB", "GERZAT BASKET") is None


def test_discover_sportsregions_club_phase_teams_finds_only_higher_phase() -> None:
    mf._SR_PHASE_TEAMS_CACHE.clear()
    mf._SR_COMP_CACHE.clear()

    existing_teams = [
        {
            "engagement_id": "200000005358458",
            "team_number": "2",
            "competition": "Départementale masculine U13",
            "competition_id": "200000002898785",
            "poule_id": "200000003057825",
        },
        {
            "engagement_id": "200000005394657",
            "team_number": "2",
            "competition": "Départementale masculine U13 - Phase 2",
            "competition_id": "200000002901284",
            "poule_id": "200000003062694",
        },
        {
            "engagement_id": "200000005402105",
            "team_number": "1",
            "competition": "Régionale masculine U13 - Division 2",
            "competition_id": "200000002901836",
            "poule_id": "200000003063634",
        },
    ]

    async def fake_fetch_comp(cid: str) -> list[tuple[int, str, str]]:
        assert cid == "200000002898785"
        return mf._parse_sportsregions_competition_phases(SAMPLE_COMP_HTML)

    async def fake_fetch_poule(pid: str) -> list[dict[str, str]]:
        if pid == "200000003069992":
            return [
                {
                    "nomEquipe1": "AIGUEPERSE BASKET CLUB - 1",
                    "nomEquipe2": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
                }
            ]
        return [{"nomEquipe1": "AUTRE CLUB - 1", "nomEquipe2": "CLERMONT BASKET - 1"}]

    with (
        patch.object(
            mf,
            "_fetch_sportsregions_competition_phases",
            new=AsyncMock(side_effect=fake_fetch_comp),
        ) as mock_comp,
        patch.object(
            mf,
            "fetch_sportsregions_poule_rencontres",
            new=AsyncMock(side_effect=fake_fetch_poule),
        ) as mock_poule,
    ):
        found = asyncio.run(
            mf.discover_sportsregions_club_phase_teams(
                "STADE CLERMONTOIS BASKET AUVERGNE", existing_teams
            )
        )

    assert mock_comp.await_count == 1
    assert mock_poule.await_count == 2
    assert len(found) == 1
    assert found[0] == {
        "engagement_id": "",
        "team_number": "2",
        "competition": "Départementale masculine U13 - Phase 3",
        "competition_id": "200000002898785",
        "poule_id": "200000003069992",
        "poule_nom": "Poule D1 A",
        "source": "sportsregions",
    }
