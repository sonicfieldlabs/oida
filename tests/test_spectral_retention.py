"""One retention policy for the history endpoint and both navigator hosts."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pytest
import soundfile as sf
from akousma import AkousmataStore
from akousmata_app import watcher
from akousmata_app.derivatives import read_derivative
from test_runtime_attribution import client  # noqa: F401


class Retained(NamedTuple):
    rid: str
    wav: Path
    views: dict[str, Path]


def _retain(gateway, tmp_path, frequency):
    path = tmp_path / f"tone-{frequency}.wav"
    sf.write(path, np.sin(np.arange(4800) * 2 * np.pi * frequency / 48000), 48000)
    response = gateway.post(
        "/gateway/listen",
        json=dict(
            path=str(path),
            remember=True,
            retain_library_audio=True,
            aperture=dict(
                mode="centaur",
                views=["complex_stft"],
                retention=dict(
                    derivatives_permitted=True,
                    expires_at=time.time() + 300,
                    permission_ref="operator:test",
                ),
            ),
        ),
    )
    assert response.status_code == 200, response.text
    rid = response.json()["akousma_id"]
    with AkousmataStore() as store:
        record = store.get(rid)
        wav = store.resolve_uri(record["audio"]["uri"])
        bundle = record["extensions"]["oida.spectral"]
        views = {
            v["view_id"]: store.objects_dir / (v["sha256"] + ".npy")
            for v in bundle["views"]
            if v["state"] == "retained"
        }
        assert views
        return Retained(rid, wav, views)


@pytest.mark.parametrize(
    "state", ["granted", "reauthorization_required", "revoked", "expired", "missing"]
)
def test_history_audio_checks_live_grant(client, tmp_path, state):  # noqa: F811
    rid, wav, _ = _retain(client, tmp_path, 440)
    original = wav.read_bytes()
    # Leave bytes present so a missing file cannot masquerade as access control.
    with AkousmataStore() as store:
        if state == "missing":
            store.conn.execute(
                "DELETE FROM akousmata_derivative_grants WHERE record_id=?", (rid,)
            )
        elif state == "expired":
            store.conn.execute(
                "UPDATE akousmata_derivative_grants SET expires_at=0 WHERE record_id=?",
                (rid,),
            )
        else:
            store.conn.execute(
                "UPDATE akousmata_derivative_grants SET state=? WHERE record_id=?",
                (state, rid),
            )
        store.conn.commit()
    audio = client.get(f"/akousmata/audio/{rid}")
    detail = client.get(f"/akousmata/records/{rid}")
    assert audio.status_code == (200 if state == "granted" else 404)
    assert detail.json()["audio_available"] is (state == "granted")
    assert (audio.content == original) is (state == "granted")
    assert wav.read_bytes() == original


def _seed_legacy_digest(rid):
    # Reproduce the pre-upgrade grant, keeping the canonical listening intact.
    with AkousmataStore() as store:
        record = store.get(rid)
        assert record["covenant"]["id"] == "river/2"
        old = dict(
            bundle=record["extensions"]["oida.spectral"],
            consent=record["provenance"].get("consent_status"),
            covenant=record["auditum"].get("covenant"),
            native_policy=record["extensions"]["oida.native-policy"],
        )
        digest = hashlib.sha256(
            json.dumps(old, sort_keys=True, separators=(",", ":")).encode()
        )
        store.conn.execute(
            "UPDATE akousmata_derivative_grants SET bundle_digest=? WHERE record_id=?",
            (digest.hexdigest(), rid),
        )
        store.conn.execute(
            "DELETE FROM akousmata_derivative_bindings WHERE record_id=?", (rid,)
        )
        store.conn.commit()


def _standalone_pass(tmp_path):
    # Run the standalone navigator in a separate interpreter. CI uses the
    # installed package; an owner checkout can be selected for interoperability.
    source = os.getenv("AKOUSMATA_TEST_SOURCE")
    standalone = subprocess.run(
        [
            sys.executable,
            "-c",
            "from akousmata_app import watcher; watcher.run_once(); print(watcher.__file__)",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": source or ""},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    if source:
        assert (
            Path(standalone.stdout.strip()).resolve()
            == Path(source).resolve() / "akousmata_app/watcher.py"
        )


def _embedded_pass(gateway, monkeypatch):
    # Enter the real Oída lifespan, wait for its initial background pass, and
    # let shutdown join the watcher before inspecting the shared store again.
    completed = threading.Event()
    run_once = watcher.run_once

    def observe_pass(**kwargs):
        result = run_once(**kwargs)
        if not result.get("skipped"):
            completed.set()
        return result

    monkeypatch.setenv("AKOUSMATA_WATCHER", "1")
    monkeypatch.setattr(watcher, "_STATE", watcher.status())
    monkeypatch.setattr(watcher, "run_once", observe_pass)
    with gateway:
        assert completed.wait(15), watcher.status()
        assert watcher.status()["derivative_grants_pending_review"] == 1
    assert not watcher.status()["enabled"]


@pytest.mark.parametrize("first", ["standalone", "embedded"])
def test_shared_store_survives_both_watchers(client, tmp_path, monkeypatch, first):  # noqa: F811
    saved = client.put(
        "/covenant",
        json=dict(name="river", text="# River\ncovenant: river/2\n", activate=True),
    )
    assert saved.status_code == 200, saved.text
    legacy = _retain(client, tmp_path, 440)
    _seed_legacy_digest(legacy.rid)
    current = _retain(client, tmp_path, 880)
    originals = {
        p: p.read_bytes()
        for pair in (legacy, current)
        for p in (pair.wav, *pair.views.values())
    }
    assert len(originals) == 2 + len(legacy.views) + len(current.views)
    query = "SELECT record_id, object_ref FROM akousmata_derivative_objects"
    with AkousmataStore() as store:
        indexed = set(map(tuple, store.conn.execute(query)))
        assert len(indexed) == len(originals)

    def check_store():
        assert {path: path.read_bytes() for path in originals} == originals
        with AkousmataStore() as store:
            grants = dict(
                store.conn.execute(
                    "SELECT record_id, state FROM akousmata_derivative_grants"
                )
            )
            assert grants == {
                legacy.rid: "reauthorization_required",
                current.rid: "granted",
            }
            assert set(map(tuple, store.conn.execute(query))) == indexed
            for view_id in legacy.views:
                with pytest.raises(ValueError, match="reauthorization"):
                    read_derivative(store, legacy.rid, view_id)
            for view_id, path in current.views.items():
                assert read_derivative(store, current.rid, view_id) == originals[path]
        assert client.get(f"/akousmata/audio/{legacy.rid}").status_code == 404
        assert (
            client.get(f"/akousmata/audio/{current.rid}").content
            == originals[current.wav]
        )

    if first == "standalone":
        _standalone_pass(tmp_path)
        check_store()
    _embedded_pass(client, monkeypatch)
    check_store()
    if first == "embedded":
        _standalone_pass(tmp_path)
        check_store()
