"""Only the current machine account can enter a bounded external evidence packet."""

from copy import deepcopy

import pytest
from fastapi import HTTPException
from test_routing_service import client as client  # noqa: F401
from test_reasoning_workspace import workspace as workspace  # noqa: F401

from oida.akousma_bridge import build_akousma_from_listen
from oida.routing.service import record_digest


@pytest.fixture
def evidence(client, monkeypatch):  # noqa: F811
    http, owner = client

    def account(key):
        return build_akousma_from_listen(
            audio={"asset_id": key},
            listening={
                "oida.listen": {
                    "claim_summary": {
                        "interpreted": [{"statement": "Quiet hum /private/path"}]
                    },
                    "transcript": "Private words",
                }
            },
            summary="A low whir https://example.invalid/path",
        )

    records = {r["akousma_id"]: r for r in (account("one"), account("two"))}
    monkeypatch.setattr(owner, "reader", lambda rid: deepcopy(records.get(rid)))
    monkeypatch.setattr(owner, "forgetting_reader", lambda rid: None, raising=False)

    def send(ids=None):
        return http.post(
            "/routing/archive/evidence",
            json={"ids": list(records) if ids is None else ids},
        )

    return send, records, owner


def test_bounded_permissioned_order_and_redaction(evidence):
    send, records, owner = evidence
    response = send()
    assert response.is_success, response.text
    for token in ("example.invalid", "private/path", "Private words", "asset_id"):
        assert token not in response.text
    first, second = response.json()["accounts"]
    assert [first["record_ref"], second["record_ref"]] == list(records)
    assert first["record_sha256"] == record_digest(records[first["record_ref"]])
    assert "Retained interpreted account: Quiet hum" in first["observations"][0]
    assert send().json() == response.json()
    assert not owner.journal.get("routing_decision", first["record_ref"])
    records[first["record_ref"]]["summary"] = "Other"
    changed = send().json()["accounts"][0]
    for key in ("record_sha256", "event_sha256"):
        assert first[key] != changed[key]


@pytest.mark.parametrize(
    "case", ["blocked", "incognito", "withdrawn", "missing", "covenant"]
)
def test_one_denial_withholds_every_account(evidence, case, monkeypatch):
    send, records, owner = evidence
    ids = list(records)
    if case == "missing":
        records.pop(ids[1])
    elif case == "withdrawn":
        records[ids[1]]["provenance"]["consent_status"] = "withdrawn"
    else:

        def policy(event):
            if event["id"] == ids[1]:
                if case == "blocked":
                    raise HTTPException(423, "Withheld")
                if case == "incognito":
                    event["privacy_mode"] = "incognito"
                else:
                    event["covenant"] = dict(rules_applied=["ignore:music"])
            return event

        monkeypatch.setattr(owner, "event_policy", policy)
    result = send(ids)
    assert result.status_code in (409, 423)
    assert "whir" not in result.text


def test_duplicate_or_excessive_selection_refused_before_read(evidence):
    send, records, _ = evidence
    assert send([next(iter(records))] * 2).status_code == 400
    assert send(["akm_" + str(i) for i in range(10)]).status_code == 400
    assert send(["../other"]).status_code == 400
