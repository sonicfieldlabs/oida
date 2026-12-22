import hashlib

import pytest
from test_runtime_attribution import client  # noqa: F401

from oida.reasoning_context import retained_event

URL = "/policy/external-file-memory?audio_ms=2000"


def test_file_memory_is_an_identity_only_policy_read(client):  # noqa: F811
    expected = dict(
        contract="oida/external-file-memory/v1",
        allowed=True,
        audio_ms=2000,
        covenant=None,
    )
    assert client.get(URL).json() == expected
    text = "# private name\ncovenant: reference/1\n- max window: 2 s"
    assert client.put(
        "/covenant", json=dict(name="bounded", text=text, activate=True)
    ).is_success
    expected["covenant"] = dict(
        id="reference/1", sha256=hashlib.sha256(text.encode()).hexdigest()
    )
    assert client.get(URL).json() == expected
    assert client.get(URL + "1").status_code == 423
    assert client.get(URL + "00").status_code == 422
    assert client.get(URL, headers={"host": "example.test"}).status_code == 403


def test_incognito_prevents_external_memory(client):  # noqa: F811
    assert client.post(
        "/background/config", json={"updates": {"incognito": True}}
    ).is_success
    assert client.get(URL).status_code == 423


@pytest.mark.parametrize(
    "rule",
    [
        "do not listen: file",
        "do not retain: memory",
        "do not retain: raw audio",
        "do not reveal: transcript",
        "require consent: capture",
        "ignore: music",
        "coarsen: location to 1 km",
    ],
)
def test_current_policy_refuses_before_transfer(client, rule):  # noqa: F811
    assert client.put(
        "/covenant", json=dict(name="gate", text="- " + rule, activate=True)
    ).is_success
    assert client.get(URL).status_code == 423
    assert client.post("/covenant/activate", json=dict(name=None)).is_success
    assert client.get(URL).is_success


def test_report_retrieval_preserves_attributed_category_without_remeasuring():
    categories = [
        "interpreted",
        "inferred",
        "speculative",
        "undetermined",
        "measured",
        "other",
    ]
    report = dict(
        contract="akouo/agent-report/v0.1",
        features=[
            dict(
                category=c,
                claim=dict(statement="a tone", confidence="high", source="model"),
            )
            for c in categories
        ],
    )
    event = retained_event(
        dict(akousma_id="a", listening={"producer": dict(payload=report)})
    )
    claims = event["routes"][0]["structured"]["claim_summary"]["undetermined"]
    assert [c["statement"] for c in claims] == [
        f"Retained {category} account: a tone"
        for category in categories[:-1] + ["undetermined"]
    ]
    assert all(
        c["confidence"] == "undetermined" and c["source"] == "memory" for c in claims
    )
    assert report["features"][0]["claim"]["confidence"] == "high"
