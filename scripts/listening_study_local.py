"""Offline MOSS transport checks with three synthetic, blind-named source WAVs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import tempfile
import time

from listening_study_signals import corpus


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", choices=["Instruct", "Thinking"], required=True)
    parser.add_argument("--seed", type=int, default=2712)
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    filename = "MOSS-Audio-4B-" + options.checkpoint
    target = root / "weights" / filename
    if not (target / "config.json").is_file():
        raise SystemExit("Local checkpoint absent")
    with tempfile.TemporaryDirectory(prefix="oida-pilot-") as tmp:
        private = Path(tmp)
        for key in list(os.environ):
            if key.startswith(
                (
                    "OIDA_",
                    "HMM_",
                    "AEAR_",
                    "AKOUSMATA_",
                    "KHIPU_",
                    "TELAR_",
                    "LISTENINGSTACK_WORKSPACE_",
                )
            ):
                del os.environ[key]
        os.environ.update(
            OIDA_DATA_DIR=str(private / "data"),
            OIDA_AUDIO_DIR=str(private / "audio"),
            AKOUSMATA_PATH=str(private / "memory"),
            AKOUSMATA_WATCHER="0",
            OIDA_TRIAL_DIR=str(private / "budget"),
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            OIDA_MOSS_RESIDENT="single",
            OIDA_MOSS_AUDIO_REPO=str(root / "MOSS-Audio"),
            OIDA_MOSS_INSTRUCT_MODEL=str(root / "weights/MOSS-Audio-4B-Instruct"),
            OIDA_MOSS_THINKING_MODEL=str(root / "weights/MOSS-Audio-4B-Thinking"),
        )
        from fastapi.testclient import TestClient
        from oida.server import create_app
        from oida.reasoning.audio_selection import selector
        from oida.reasoning.model_catalog import find_model_spec

        model = selector(find_model_spec("oida_moss", filename)).model_dump()
        # The two checkpoints are qualified for different roles. These are
        # transport checks. Their prose is not a head-to-head quality score.
        preset = "basic" if options.checkpoint == "Instruct" else "music"
        signals = list(corpus()[0].items())
        random.Random(options.seed).shuffle(signals)
        with TestClient(
            create_app(profile="mac-mps"), base_url="http://127.0.0.1:8765"
        ) as client:
            start = time.monotonic()
            loaded = client.post(
                "/engine/warm-selection",
                json=dict(audio_model=model, operation_id="warm"),
            )
            loaded.raise_for_status()
            if loaded.json()["model_id"] != model["model_id"]:
                raise ValueError("Unexpected checkpoint")
            print(
                json.dumps(
                    dict(
                        model_id=model["model_id"],
                        load_s=round(time.monotonic() - start, 2),
                    )
                ),
                flush=True,
            )
            for index, (kind, signal) in enumerate(signals):
                path = private / f"{index:03d}.wav"
                path.write_bytes(signal.wav)
                start = time.monotonic()
                response = client.post(
                    "/gateway/listen",
                    json=dict(
                        audio_model=model,
                        operation_id=f"pilot-{index}",
                        privacy_mode="incognito",
                        ephemeral_delivery=True,
                        consent_granted=True,
                        raw_audio_policy="not_stored",
                        route_preset=preset,
                        path=str(path),
                        max_new_tokens=160,
                        thinking_budget=48,
                    ),
                )
                response.raise_for_status()
                payload = response.json()
                event = payload.get("listening_event") or {}
                receipts = event.get("pass_provenance") or []
                if not receipts or not all(
                    r.get("actual_audio_model") == model for r in receipts
                ):
                    raise ValueError("Missing or mismatched deployment")
                if payload.get("retention_allowed") is not False or event["id"] in str(
                    client.get("/background/status").json()
                ):
                    raise ValueError("Unexpected history retention")
                print(
                    json.dumps(
                        dict(
                            probe=kind,
                            elapsed_s=round(time.monotonic() - start, 2),
                            preset=preset,
                            passes=event["listening_plan"]["pass_status"],
                            reading=event["reading"][:700],
                        ),
                        ensure_ascii=False,
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    main()
