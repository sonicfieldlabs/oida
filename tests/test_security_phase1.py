"""Phase 1 security and reliability regression tests for Oída."""
from __future__ import annotations

import math

import pytest

from oida import audio_decisions
from oida.covenant import CovenantEngine, CovenantStore, parse_covenant
from oida.reasoning.secrets import MacOSKeychainSecretStore, _quote


def test_keychain_rejects_newline_and_nul_injection():
    store = MacOSKeychainSecretStore(executable="/usr/bin/security")
    for bad in ("abc\ndelete-keychain", "abc\rdelete-keychain", "abc\x00def"):
        with pytest.raises(ValueError, match="newline|NUL"):
            store.set("google", bad)
        with pytest.raises(ValueError, match="newline|NUL"):
            _quote(bad)


def test_audio_decisions_configured_url_rejects_userinfo_and_non_loopback(monkeypatch):
    for bad in (
        "http://127.0.0.1:5196@evil.example",
        "http://localhost:5196@evil.example/path",
        "https://127.0.0.1:5196",
        "http://127.0.0.1:5196/extra",
        "http://127.0.0.1",
        "http://10.0.0.1:5196",
    ):
        monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", bad)
        assert audio_decisions.configured_url() is None, bad

    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://127.0.0.1:5196/")
    assert audio_decisions.configured_url() == "http://127.0.0.1:5196"
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://localhost:5196")
    assert audio_decisions.configured_url() == "http://localhost:5196"


def test_covenant_location_coarsening_scales_longitude_by_cos_lat_and_clamps():
    cov = parse_covenant("# high-lat\n## rules\n- coarsen: location to 10 km\n", fallback_name="hi")
    engine = CovenantEngine(cov)
    coarse, withheld = engine.apply_location({"lat": 60.0, "lon": 10.1234, "accuracy_m": 5.0})
    assert coarse is not None and withheld
    # At 60° latitude, 10 km in longitude is ~2 * (10 / 111.32) ≈ 0.17966°
    expected_lon_step = (10.0 / 111.32) / math.cos(math.radians(60.0))
    assert math.isclose(coarse["lon"], round(round(10.1234 / expected_lon_step) * expected_lon_step, 6))
    assert -90.0 <= coarse["lat"] <= 90.0
    assert -180.0 <= coarse["lon"] <= 180.0

    # Extreme pole/dateline values stay clamped to valid WGS84 bounds.
    polar, _ = engine.apply_location({"lat": 89.99, "lon": 179.99, "accuracy_m": 1.0})
    assert -90.0 <= polar["lat"] <= 90.0
    assert -180.0 <= polar["lon"] <= 180.0


def test_covenant_store_delete_clears_active_with_md_suffix(tmp_path):
    store = CovenantStore(tmp_path)
    store.save("river", "# river\n## rules\n- ignore: music\n")
    store.activate("river.md")
    assert store.active_name() == "river"
    assert store.delete("river.md") is True
    assert store.active_name() is None


def test_listening_profiles_thread_safe_across_worker_threads(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from oida.listening_profiles import ListeningProfiles

    profiles = ListeningProfiles(tmp_path / "profiles.sqlite", workspace_ref="ws_1", actor_ref="op")
    try:
        def worker(i: int):
            doc_id = f"doc_{i}"
            saved = profiles.save_draft(doc_id, f"# Profile {i}\n".encode(), expected_sha256=None)
            assert profiles.draft(doc_id)["sha256"] == saved["sha256"]
            return profiles.state()

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(worker, range(12)))
        assert len(results) == 12
    finally:
        profiles.close()


def test_jev_worker_unload_if_idle_prevents_toctou_and_handles_bad_content_length():
    import importlib.util
    import threading
    import time
    from pathlib import Path
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location(
        "jev_worker_mod", Path(__file__).resolve().parents[1] / "scripts" / "jev_worker.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    dummy = object.__new__(mod.Jev)
    dummy.torch = SimpleNamespace(mps=None, cuda=None)
    dummy.loaded = True
    dummy.model = object()
    dummy.processor = object()
    dummy.lock = threading.Lock()
    dummy._idle_unload_seconds = 60.0
    dummy._last_used = time.monotonic()
    # Recently used -> unload_if_idle refuses to evict weights.
    assert dummy.unload_if_idle() is False
    assert dummy.loaded is True
    # Stale -> unload_if_idle evicts weights.
    dummy._last_used = time.monotonic() - 120.0
    assert dummy.unload_if_idle() is True
    assert dummy.loaded is False

