"""Catalog-only tests. No request may start a worker, inference or a lease."""

import json
import pytest
from fastapi.testclient import TestClient
from akousma.resource_admission import heavy_lease
from oida.server import create_app
from oida.specialists.runtime import Specialists


def row(tasks, task):
    return next(t for t in tasks if t["id"] == task)["deployments"][0]


def test_owner_catalog_parity_without_execution(tmp_path, monkeypatch):
    for key in ("OIDA_DEEP_CONFIG", "OIDA_SPECIALISTS_CONFIG", "OIDA_RESEARCH_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("OIDA_DEEP_MOCK", "1")
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    monkeypatch.setattr(Specialists, "run_worker", lambda *a: pytest.fail("inference"))
    options = client.get("/listening/options").json()
    response = client.get("/capabilities")
    assert response.status_code == 200 and len(response.content) < 512 * 1024
    catalog = response.json()
    assert not (tmp_path / "leases").exists()
    assert catalog["legacy_models"] == options["models"]
    assert catalog["specialist_tasks"] == options["specialist_tasks"]
    assert catalog["contract"] == "listening-stack/capability-catalog/v1"
    assert str(tmp_path) not in response.text
    for model in options["models"]:
        state = model["capability"]["state"]
        assert model["available"] == state["available"]
        assert state["available"] or state["reason_code"] and state["reason"]
    mellow = next(m for m in options["models"] if m["name"].startswith("Mellow"))
    assert mellow["capability"]["resources"]["weight_gb"] == 0.67
    assert mellow["capability"]["state"]["reason_code"] == "adapter_required"
    omni = row(options["specialist_tasks"], "omni_3b")
    assert omni["available"] and omni["simulated"] and not omni["validated"]
    assert not omni["capability"]["state"]["admitted"]
    assert omni["capability"]["resources"]["measured_peak_mib"] is None
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "255")
    blocked = row(client.get("/capabilities").json()["specialist_tasks"], "omni_3b")
    assert (
        not blocked["available"]
        and blocked["capability"]["state"]["reason_code"] == "over_budget"
    )


def test_uninstalled_and_unverified_are_not_selectable(tmp_path, monkeypatch):
    monkeypatch.delenv("OIDA_RESEARCH_PROFILE", raising=False)
    monkeypatch.delenv("OIDA_DEEP_MOCK", raising=False)
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    runtime = Specialists()
    options = runtime.options()
    af = next(t for t in options if t["id"] == "audio_flamingo")
    assert af["variants"][0]["state"]["reason_code"] == "adapter_required"
    assert (
        row(options, "audio_flamingo")["capability"]["state"]["reason_code"]
        == "research_disabled"
    )
    assert (
        row(options, "omni_7b")["capability"]["state"]["reason_code"]
        == "not_provisioned"
    )
    assert row(options, "bioacoustics")["capability"]["resources"]["backend"] == "tf"
    runtime.errors["omni_7b"] = "Specialist not admitted"
    assert (
        row(runtime.options(), "omni_7b")["capability"]["state"]["reason_code"]
        == "unverified"
    )


def test_selected_specialist_budget_and_live_contention(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    monkeypatch.delenv("OIDA_DEEP_MOCK", raising=False)
    runtime = Specialists()
    runtime.defaults["omni_3b"] = "chosen"
    runtime.entries["omni_3b", "chosen"] = dict(
        task="omni_3b",
        repository="Qwen/Qwen2.5-Omni-3B",
        manifest=dict(
            id="chosen",
            components=[dict(revision="abc")],
            max_input_seconds=30,
            measured_peak_memory_mib=920,
            validation_receipt="abc",
            profile=dict(
                runtime_backend="cpu", est_ram_gb=12, worker_env="/private/env"
            ),
        ),
    )
    monkeypatch.setattr(runtime, "verify", lambda entry: [])
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "12288")

    def selected():
        return row(runtime.options(), "omni_3b")

    assert selected()["available"]
    assert "/private/env" not in json.dumps(selected())
    info = selected()["capability"]
    assert info["resources"]["peak_method"] == "worker_peak_rss"
    assert info["resources"]["reservation_mib"] == 12288
    assert info["controls"]["max_input_seconds"] == 30
    with heavy_lease("other", "testing"):
        assert selected()["capability"]["state"]["reason_code"] == "busy"
        assert selected()["validated"]
    assert selected()["available"]
    monkeypatch.setattr(runtime, "verify", lambda entry: ["Changed artifact"])
    assert selected()["capability"]["state"]["reason_code"] == "unverified"


def test_discovery_alone_does_not_admit_a_checkpoint(tmp_path, monkeypatch):
    from akousma.resource_admission import admission_status
    from oida.reasoning.model_catalog import describe_audio

    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    target = str(tmp_path / "private" / "test-model")
    model = dict(
        id="local:123",
        installed=True,
        loaded=False,
        available=True,
        configured=False,
        size_gb=1.5,
        capabilities=["audio"],
        qualification_level="local_runtime_detected",
    )
    describe_audio(
        model, None, admission_status(), profile="mac-mps", local_target=target
    )
    assert model["installed"] and not model["available"]
    assert model["capability"]["state"]["reason_code"] == "unverified"
    assert model["capability"]["resources"]["installed_weights_gib"] == 1.5
    assert target not in json.dumps(model)
