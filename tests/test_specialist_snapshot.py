import threading
import time

from akousma.resource_admission import admission_status
from oida.specialists import catalog, deep
from oida.specialists.runtime import Specialists


def test_background_inventory_and_fail_closed_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("OIDA_RESEARCH_PROFILE", "noncommercial_research")
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    lib = tmp_path / "env/lib/python3.13/site-packages"
    lib.mkdir(parents=True)
    package = lib / "package"
    package.mkdir()
    python = tmp_path / "env/bin/python"
    python.parent.mkdir()
    python.touch()
    (tmp_path / "env/pyvenv.cfg").touch()
    weight = tmp_path / "checkpoint"
    weight.write_bytes(b"ok")
    owner = Specialists(isolated=True)
    key = ("audio_flamingo", "audio-flamingo-3")
    entry = dict(
        task=key[0],
        adapter=key[1],
        manifest=dict(id=key[1], measured_peak_memory_mib=10),
        provisioning=deep.CONTRACT,
        files={str(weight): "pin"},
        checkpoint=str(weight),
        python=str(python),
    )
    owner.entries[key] = entry
    owner.defaults[key[0]] = key[1]
    started = threading.Event()
    allow = threading.Event()
    checks = []

    def verify(item):
        checks.append(item)
        started.set()
        assert allow.wait(5)
        return ["added"] if list(package.iterdir()) else []

    monkeypatch.setattr(owner, "verify", verify)
    view = catalog.SpecialistCatalog(owner)

    def read():
        return next(t for t in view.options(admission_status()) if t["id"] == key[0])[
            "deployments"
        ][0]

    assert read()["available"] and not checks
    (package / "extra.py").touch()
    view.refresh_after = 0
    assert read()["catalog_check"]["refreshing"] and started.wait(1)
    for _ in range(6):
        assert read()["catalog_check"]["refreshing"]
    assert checks == [entry] and owner.verify is verify
    view.expires_after = 0
    assert not read()["available"]
    view.refresh_after = 20
    view.expires_after = 60
    allow.set()
    for _ in range(100):
        if not view.refreshing:
            break
        time.sleep(0.01)
    assert not read()["available"]
    (package / "extra.py").unlink()
    view = catalog.SpecialistCatalog(owner)
    monkeypatch.delenv("OIDA_RESEARCH_PROFILE")
    assert read()["capability"]["state"]["reason_code"] == "research_disabled"
    monkeypatch.setenv("OIDA_RESEARCH_PROFILE", "noncommercial_research")
    weight.write_bytes(b"modified")
    assert not read()["available"]
    weight.unlink()
    assert not read()["available"]
