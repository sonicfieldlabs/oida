from fastapi import FastAPI
from fastapi.testclient import TestClient

from oida.routes import analysis


def test_discovery_preserves_explicit_id_and_skips_acoustic_service(monkeypatch):
    app = FastAPI()
    app.include_router(analysis.build_router(None, None, None, None))
    monkeypatch.setattr(analysis.api, "discovery", lambda model: dict(selected=model))
    monkeypatch.setattr(analysis.api, "status", lambda model: dict(index=model))
    with TestClient(app) as client:
        url = "/embeddings/status?model_id=clap%40second"
        assert client.get(url + "&catalog_only=true").json() == {"selected": "clap@second"}
        assert client.get(url).json() == {"index": "clap@second"}
