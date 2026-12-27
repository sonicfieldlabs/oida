from __future__ import annotations

from akouo_contract import load_manifest

AKOUO_OWNER = load_manifest()
SPEECH_EVIDENCE = "oida:perception:speech-content"

CLAIM_CATEGORIES = [
    "heard",
    "measured",
    "inferred",
    "interpreted",
    "speculative",
    "undetermined",
]

MODE_GUIDANCE = {
    s["id"]: s["summary"] for s in AKOUO_OWNER["skills"] if s["kind"] == "mode"
}
LISTENING_MODES = list(MODE_GUIDANCE)


def empty_claim_taxonomy() -> dict[str, list[dict[str, str]]]:
    return {category: [] for category in CLAIM_CATEGORIES}


def empty_mediations() -> dict[str, list[str]]:
    return {
        "technical": [],
        "cultural": [],
        "spatial": [],
        "bodily": [],
        "archival": [],
        "computational": [],
    }


def empty_risks() -> dict[str, list[str]]:
    return {
        "hallucination": [],
        "over_identification": [],
        "cultural_flattening": [],
        "forensic_overreach": [],
        "source_confusion": [],
        "aesthetic_overstatement": [],
    }
