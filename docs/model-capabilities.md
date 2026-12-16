# Reading model capabilities

GET /listening/options keeps model IDs, explicit audio_model selectors and the default specialist
per task. GET /capabilities returns the same model rows as legacy_models and the same specialist_tasks.
Read the optional capability object on a model or a task's deployment. Earlier servers may omit it.

- identity binds a task and model to a provider, family, variant, deployment and revision.
  Select with the existing selector or deployment ID. The variants list is descriptive only.
- state separates installation, configuration, admission, availability, loading and simulation.
  Show reason when unavailable. Retry busy later. A newly discovered checkpoint still needs selection
  and verification. A probe records an earlier inference and cannot guarantee current reachability.
- resources distinguishes estimated weight GB from installed safetensor GiB. The budget, managed
  reservation and peaks are MiB. A worker RSS peak does not measure device memory. Do not add them.
- usage describes local or external execution, licence, research profile and visual consent.
  Preserve per-request consent and the listening covenant independently of catalog state.
- controls lists operations and input bounds. For a selected specialist the manifest's validated
  bound takes precedence over the uninstalled profile's design ceiling.
- evidence describes verification scope. Simulated results only exercise routing. A validation
  receipt does not establish recognition accuracy. Null means unknown or inapplicable.

Model-free reads do not reserve resources. The specialist checks its artifacts again before
execution. A failed explicit selection cannot silently choose another deployment.

## Verified deep deployments

The nine listening tasks still accept at most three distinct tasks per request.
Select a variant by deployment ID. Only a real admission creates a selector.
Use the exact worker environment in Listening Stack’s omni-requirements.txt
with CPython 3.13.18 on Apple silicon. Keep it separate from the service and
other model environments. All four profiles require explicit noncommercial
research opt-in and produce text only.

| Task | Deployment ID | Required execution | Reservation |
|---|---|---|---|
| audio_flamingo | audio-flamingo-3 | Standard, bf16 | 22 GiB |
| audio_flamingo | audio-flamingo-3-think | bf16, PEFT 0.18.1, reviewed trainables and adapter | 23 GiB |
| music_flamingo | music-flamingo-2601 | bf16 | 22 GiB |
| omni_3b | qwen25-omni-3b | bf16, Qwen2_5OmniThinkerForConditionalGeneration, qwen-omni-utils 0.0.9 | 14 GiB |

The worker uses Transformers 5.24.1, Torch 2.15.0, torchvision 0.29.2,
Accelerate 1.16.0, librosa 1.1.0 and psutil 7.2.2. The installer locks the
full package set. The worker casts only floating inputs. The Think loader
checks the pinned base and both configs, loads the embedding table, maps
the legacy language model prefix and requires all 392 LoRA tensors to match
196 projections. Think requires an explicit selection even when it is the
only admitted variant. Missing or invalid Think weights never select Standard.
Only Omni accepts an optional visual and requires consent, the configured
visual root and a matching content hash.

The admission ceiling for each of these deployments is 60 seconds. A longer
architecture limit does not extend a receipt. Before loading, the worker
requires normal system memory pressure and enough space under both the host
estimate and Metal’s recommended working set. The estimate takes the larger
of psutil available memory and free plus file-backed pages. Some file-backed
pages may be in use. This is a preflight estimate, with no guarantee against
compression, swap or pressure from unrelated processes.

The device peak is the largest sampled driver allocation at load boundaries,
the first logits step (prefill), later logits steps (decode) and return.
The worker empties unused cache after loading and when usage grows by more
than 2 GiB over the loaded sample. Peaks between samples may be higher.
Read device_peak_mib and measured_peak_mib separately. The latter reports
process RSS. Unified memory overlaps. CUDA and MLX measurements are absent
on this MPS path. Output text remains an uncalibrated hypothesis.

### Unavailable models

- Perch 2.0 originates in google-research/perch-hoplite. The reviewed
  cgeorgiaw/Perch export at c3c3c816976a6c1bb75140b8fbaef7397a6f708f
  requires CUDA. Another export needs independent source, signature, label,
  threshold, tensor-shape and host validation.
- Omni 7B has no approved resource profile or real validation on this host.
- Mellow remains experimental_bridge_required. A local adapter would have
  to pin the v0 configuration and a v0 or v0_s checkpoint independently,
  validate two authorized audio inputs, preserve their order and accept
  a text prompt. Return bounded free-form text with source hashes, checkpoint,
  runtime and limitations. Refuse a missing second input. The 0.67 GB catalog
  estimate covers approximately 167 million FP32 parameters, excluding bundled
  resources and alternate checkpoints. No bridge or host qualification exists.

## Reading interval hypotheses

For the four text deployments above, require the result contract
`oida/interval-hypotheses/v1`. A completed lane may still be undetermined.
Only `hypotheses` supplies playable descriptions. Each row has excerpt-relative
start and end seconds and corresponding source times. Use the source times
for the original recording or session clock. An extracted file starts at
zero. The ordinary `text` field renders the same rows.

`coverage_windows` partitions the worker input. The processor's feature
mask counts input frames where available. Neither indicates what the model
understood. `described_seconds` sums accepted, nonoverlapping durations.
Rejecting an interval never moves either endpoint. An exclusion index of
zero applies to the answer as a whole or an unanchored fragment. Positive
indices refer to interval candidates in order of appearance. Repeated
descriptions at distinct times stay visible with a caution about recurrence.
An interval can be well formed and acoustically wrong.

Use the lane limitations and the generation stop reason together. Long
exact token loops stop decoding. Duration budgets are 48 plus the ceiling
of three tokens per second for Standard and Omni or four for Think and
Music, capped at 224, 208, 288 and 256 respectively. Ungrounded continuation,
malformed time references, dialogue and unfinished tails may be excluded.
The parser recognizes numerical seconds, clock ranges and common dash
variants. Untimed free prose leads to abstention.

Only explicit, permitted memory writes keep the permitted original as a
private sibling in the local trace file. Trace reads, exports, session
history, shared records and reasoning use the checked result. Forget the
trace to remove its original. The summary omits duplicate frames and
deployment details. A changed Covenant can prevent result recovery.
Free-form specialist hypotheses require permission to include potential
speech in reasoning. Their attribution stays interpretive. Do not use a
description to authorize actions, identify a speaker or establish a fact.

Music uses 30-second processor blocks. With the reviewed weights and front
end, a final nonempty block of at most 320 samples at 16 kHz produces no
encoder token. This also affects very short clips. In this case the whole
description abstains with `empty_encoder_window`. The worker keeps the
exact source duration and performs no model inference. Other evidence
remains independent.

## Specialist catalog freshness

Deep specialist admission still checks the entire deployment at startup and
again before worker execution. The listening options endpoint projects the
last admission with current resource pressure. Each read checks research
opt-in, pinned file identities, interpreter and environment roots. A changed
file or missing volume makes that deployment unavailable immediately.

The first catalog read after 20 seconds requests one background inventory
refresh. Changes inside nested packages can remain unseen until that walk.
A failed check or an admission older than 60 seconds makes the row unavailable
until a successful verification. Read `catalog_check.age_seconds`, `refreshing`
and `stale` on individual deployments. A refresh in progress can coexist with
a still-current admission. The display snapshot cannot authorize execution.
