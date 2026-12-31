import importlib.util
import sys
from collections import deque
from email.utils import formatdate
from pathlib import Path

import httpx
import pytest

UUIDS = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1, 3)]
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'


@pytest.fixture
def run_sync(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "sync_logos.py"
    spec = importlib.util.spec_from_file_location("sync_logos", script)
    assert spec is not None and spec.loader is not None
    sync_logos = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync_logos)

    archive = tmp_path / "logos"
    archive.mkdir()
    existing = archive / "00000000-0000-0000-0000-000000000003.svg"
    existing.write_bytes(SVG)
    monkeypatch.setattr(
        sync_logos,
        "fetch_national_logos",
        lambda: {**dict(zip(UUIDS, ("A", "B"))), existing.stem: "C"},
    )
    real_client = httpx.Client

    def run(responses, *, workers=1, wall_time=100.0):
        requests = []
        queue = deque(responses)

        def respond(request):
            requests.append((request.url.path.split("/")[-1], clock))
            return queue.popleft()

        clock = 0.0

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def make_client(**kwargs):
            kwargs.pop("proxy")
            return real_client(transport=httpx.MockTransport(respond), **kwargs)

        monkeypatch.setattr(sync_logos, "monotonic", lambda: clock, raising=False)
        monkeypatch.setattr(sync_logos, "sleep", sleep, raising=False)
        monkeypatch.setattr(sync_logos, "time", lambda: wall_time, raising=False)
        monkeypatch.setattr(httpx, "Client", make_client)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sync_logos",
                "--national",
                "--allow-partial",
                "--dest",
                str(archive),
                "--local-dir",
                str(tmp_path / "no-local-logos"),
                "--workers",
                str(workers),
            ],
        )
        status = sync_logos.main()
        assert existing.read_bytes() == SVG
        return status, requests

    return run


def test_waf_denial_stops_even_a_partial_parallel_sync(run_sync):
    status, requests = run_sync(
        [
            httpx.Response(403, headers={"content-type": "text/html"}),
            httpx.Response(200, content=SVG),
        ],
        workers=8,
    )

    assert status != 0
    assert [uuid for uuid, _ in requests] == UUIDS[:1]


@pytest.mark.parametrize("retry_after", ["4", formatdate(104, usegmt=True)])
def test_rate_limit_waits_then_retries_the_same_logo(run_sync, retry_after):
    status, requests = run_sync(
        [
            httpx.Response(429, headers={"retry-after": retry_after}),
            httpx.Response(200, content=SVG),
            httpx.Response(200, content=SVG),
        ]
    )

    assert status == 0
    assert [uuid for uuid, _ in requests] == [UUIDS[0], *UUIDS]
    assert requests[1][1] == pytest.approx(4)
    assert requests[2][1] - requests[1][1] >= 1 / 3 - 1e-9


@pytest.mark.parametrize("retry_after", ["1", "60"])
def test_repeated_or_long_rate_limit_aborts_partial_sync(run_sync, retry_after):
    status, requests = run_sync(
        [
            httpx.Response(429, headers={"retry-after": retry_after}),
            httpx.Response(429),
        ]
    )

    assert status != 0
    assert [uuid for uuid, _ in requests] == (
        UUIDS[:1] * 2 if retry_after == "1" else UUIDS[:1]
    )


def test_corrupt_webp_is_rejected(tmp_path):
    pytest.importorskip("PIL")
    script = Path(__file__).resolve().parents[2] / "scripts" / "sync_logos.py"
    spec = importlib.util.spec_from_file_location("sync_logos_extra", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    corrupt_webp = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00corrupt_data"
    assert mod.detect_image_ext(corrupt_webp) == ".webp"
    assert mod.validate_raster_image(corrupt_webp) is False

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=corrupt_webp)
        )
    )
    ok, info, _, _ = mod._download_once(client, UUIDS[0], tmp_path, as_webp=True)
    assert ok is False
    assert info == "corrupt_image"
    assert not (tmp_path / f"{UUIDS[0]}.webp").exists()


def test_write_logo_index_is_atomic(tmp_path):
    import json

    script = Path(__file__).resolve().parents[2] / "scripts" / "sync_logos.py"
    spec = importlib.util.spec_from_file_location("sync_logos_index", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    index_path = tmp_path / "index.json"
    mod.write_logo_index(index_path, {"9282": UUIDS[0]}, {"ARA0063029": UUIDS[0]})
    data = json.loads(index_path.read_text(encoding="utf-8"))
    assert data == {
        "version": 1,
        "by_org_id": {"9282": UUIDS[0]},
        "by_code": {"ARA0063029": UUIDS[0]},
    }
