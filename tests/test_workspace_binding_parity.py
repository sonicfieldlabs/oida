"""The workspace binding cases every Listening Stack owner reads the same way.

The table in tests/fixtures/workspace-binding-cases.json is identical in each owner that reads the
binding headers; change it in all of them together.
"""

import json
from pathlib import Path

import pytest

from oida.workspace_compat import workspace_binding_headers


def read(headers):
    return workspace_binding_headers(headers)[:2]


CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "workspace-binding-cases.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_workspace_binding_parity(case):
    try:
        got = list(read(case["headers"]))
    except ValueError:
        got = "conflict"
    assert got == case["expect"]
