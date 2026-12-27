# AKOÚŌ benchmark bridge

The two wire shapes follow the AKOÚŌ app's `app/src/akouo/benchmark.ts`.
The bridge deliberately supports a narrow audio subset. Neither shape is a
Sonic Field evaluation envelope. Neither builder opens a file or sends a request.

| Builder | Endpoint | Accepted input |
| --- | --- | --- |
| `build_save_benchmark_payload` | `/api/runs` | An existing audio `CommandOutput`, public model, provider and modality aliases, and a blind ID. Produces nested `result`, `input`, `model` and `agent`. |
| `build_direct_benchmark_payload` | `/api/runs/direct` | An owner command, explicitly supplied WAV bytes, public model and provider aliases and a blind ID. Produces `command`, `input`, `model` and `options`. |

Generate `blind_object_name` independently of content with `uuid.uuid4().hex`.
Keep the lookup table private. Use short public aliases with letters, digits,
hyphens or underscores. Never encode recording names, paths, user names or
secrets in aliases. Both builders take `focused=False` by default. Setting it to
`True` adds only the study's fixed question. The old flat builder signature,
including `audio_path`, is intentionally unsupported.

Save validates both the source and the projection with the packaged
`command-output` schema. It preserves declared skill and mode IDs and a
restricted set of formatted DSP claims about duration, sample rate, channels,
peak, RMS and onset density. It replaces object labels at every level and drops
other prose, prompts, references, provenance and optional metadata. Keep the
original locally for audit. This lossy projection cannot score writing or
establish the accuracy of the measurements. Comparative results require a
different projection and are rejected.

Direct accepts canonical untagged mono or stereo PCM16 WAV at 8–192 kHz up to
25 MiB. Both object names and the attachment name use the blind ID. The
attachment **contains the original signal**. Renaming a recording grants no
permission to share it. The requested audio mode cannot prove delivery.

## Offline checks

Run from the Oída checkout using an existing environment.

```sh
.venv/bin/python -m pytest -q tests/test_bench_adapter.py
.venv/bin/python -m bench_adapter.check_contract ../akouo
```

The second command is an optional maintainer check against a trusted local
AKOÚŌ checkout with its TypeScript compiler already present. It compares the
installed schemas with the owner and type-checks the two golden JSON fixtures
against the actual interfaces using a temporary source and no emit. A positive
result establishes client shape compatibility only.

`validate_payload(endpoint, payload)` reconstructs the supported shape and
rejects extra fields or a mismatched endpoint. `post_payload` additionally
requires explicit `allow_export=True`, valid packaged fixtures and an exact
loopback API path. The loopback server can itself forward audio or incur cost.
Verify its destination, policy and authority before opting in. The
[offline study](../docs/listening-study.md) never posts.
