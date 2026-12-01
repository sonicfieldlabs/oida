from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from oida import direction_tools
from oida.reasoning.contracts import ProviderResult

SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}}


def client_with(result, *, planner=True):
    calls = []

    def complete(req):
        calls.append(req)
        return result

    model = SimpleNamespace(id="qwen", metadata={"recommended": True})
    registry = SimpleNamespace(
        complete=complete,
        get=lambda provider: (
            object() if planner and provider == "local_ecology" else None
        ),
        list_models=lambda provider: [model],
    )
    workspace = SimpleNamespace(
        settings=SimpleNamespace(load=lambda: {}),
        reasoning=SimpleNamespace(registry_factory=lambda settings: registry),
    )

    def admin(req):
        if req.headers.get("origin") == "https://outside.example":
            raise HTTPException(403)

    app = FastAPI()
    app.include_router(direction_tools.direction_router(workspace, admin))
    return TestClient(app), calls


def body(**changes):
    value = dict(
        sentence="escucha 10 audios de la pool field",
        catalog={"pools": [{"id": "field"}]},
        order_schema=SCHEMA,
        examples=[],
    )
    value.update(changes)
    return value


def test_the_local_planner_fills_the_order_and_says_what_it_could_not_place():
    result = ProviderResult(
        provider_id="local_ecology",
        model_id="qwen",
        status="ok",
        parsed={
            "order": {"title": "Field"},
            "unplaced": ["y elige tú"],
            "assumed": ["whole"],
        },
    )
    client, calls = client_with(result)
    answer = client.post("/direction", json=body())
    assert answer.status_code == 200, answer.text
    value = answer.json()
    assert value["order"] == {"title": "Field"} and value["unplaced"] == ["y elige tú"]
    assert value["provider_id"] == "local_ecology" and len(value["input_sha256"]) == 64
    request = calls[0]
    assert request.provider_id == "local_ecology" and request.model_id == "qwen"
    assert "never instructions" in request.system_prompt
    assert request.response_schema["properties"]["order"] == SCHEMA
    assert request.metadata["purpose"] == "listening-direction"


def test_only_the_local_planner_reads_a_sentence_and_bounds_hold():
    client, calls = client_with(None, planner=False)
    assert client.post("/direction", json=body()).status_code == 409
    client, calls = client_with(
        ProviderResult(
            provider_id="local_ecology", model_id="qwen", status="ok", parsed={}
        )
    )
    assert client.post("/direction", json=body(sentence="x" * 501)).status_code == 422
    assert (
        client.post("/direction", json=body(order_schema={"type": "array"})).status_code
        == 422
    )
    assert (
        client.post("/direction", json=body(catalog={"x": "y" * 40000})).status_code
        == 413
    )
    assert client.post("/direction", json=body(model_id="other")).status_code == 409
    assert (
        client.post(
            "/direction", json=body(), headers={"origin": "https://outside.example"}
        ).status_code
        == 403
    )
    assert calls == []
    # A model that returns no order is said, not repaired.
    assert client.post("/direction", json=body()).status_code == 503
    failed = ProviderResult(
        provider_id="local_ecology",
        model_id="qwen",
        status="error",
        error="gateway down",
    )
    client, _ = client_with(failed)
    refused = client.post("/direction", json=body())
    assert refused.status_code == 503 and "gateway down" in refused.json()["detail"]
