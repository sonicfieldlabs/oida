# Local blind listening pilot

This checkout provides an offline rehearsal for signal measurement and
comparison. It runs Oída DSP, the AKOÚŌ command builder, the ephemeral event
projection and the [benchmark save projection](../bench_adapter/README.md).
It accepts no user recordings, loads no model or real listening identity,
contacts no service, and writes no study files by default.

## Replay

Run from the checkout with its existing environment.

```sh
.venv/bin/python -m scripts.listening_study --seed oida-local-rehearsal-01
.venv/bin/python -m pytest -q tests/test_bench_adapter.py tests/test_listening_study.py
```

The public seed above is for regression checks. For a fresh blind packet,
omit the seed and choose a new directory under private local storage.

```sh
.venv/bin/python -m scripts.listening_study --output "$HOME/oida-pilot-01"
```

The command creates an owner-only directory and refuses an existing target.
`blind/` contains WAVs and a manifest with opaque IDs, presentation sequence,
A/B slots, digests, question, synthetic identity digest, input recipe, runtime
versions and source hashes. `private/` contains the seed and answers in
`key.json`, per-trial receipts and the final summary. Keep the console summary
private too. A missing summary means incomplete work. Never submit the parent
directory, key, results, study generator or seed as a blind packet. A reviewer
who knows the generator can recognize the stimuli or match hashes. This is a
control against label cues, with no claim of secrecy or independent human blinding.

Replaying the private seed under the same runtime and sources reproduces the
schedule, WAV bytes and metrics. Compare the summary's manifest digest before
combining observations. Changes to software, preprocessing or the corpus create
a new comparison. The actor receiving each trial sees no answer key.

## Protocol

- Generate six-second mono PCM16 WAVs at 16 kHz. Shuffle silence, an ascending
  sweep and separated pulses first. Verify the submitted bytes, decode recipe,
  order, mode and receipts. A local classifier distinguishes the three from
  zero samples, rising crossing counts and three isolated energy bursts.
- Present nine single windows and three pairs twice. Singles cover silence,
  a quiet steady tone, a transient, changing texture, two synthetic field
  proxies, two inharmonic mixtures and modulated tones in noise as a speech
  proxy. No speech, music recordings or field material are present. The pairs
  encode early versus late pulses, a 250 ms offset and one silent input.
- Hold `/tech`, `signal-inspection-listening`, revision, zero output tokens,
  rate and PCM fixed. Six cases start without focus and six start with
  “What changes, when, and what cannot be established?” Reverse the condition
  for each case in the second block. A fresh ID names every presentation.
- Reverse each A/B pair under both conditions. A separate negative control
  swaps bytes under unchanged IDs and must stop before DSP. The covenant
  `ignore: speech` must remove both speech and transcription passes. This
  exercises a policy rule without a provider or voice detector.
- Repeat the transient and texture cases under both question conditions with
  two synthetic perspectives, one attending to attacks and gaps and one to
  sustained spectral changes. The orientation enters the event projection
  after measurement. Compare digests and the selected signal fields against
  the identity-off trials. This checks measurement stability only.
- Separate delivery failure from detection error. A missing attachment,
  receipt mismatch, failed probe or incomplete block stops the run. Onset
  errors remain visible in successful runs. No failed call is retried.

## Local observation on 2026-12-27

The regression seed produced 41 trials and 53 DSP passes. All three local
probes were distinguished. Selected measurements were identical in 12/12
question pairs, 6/6 source reversals after remapping and 8/8 orientation
controls. The wrong-label and denied-speech controls passed. The descriptive
95% Wilson interval for 12/12 unchanged pairs is 0.7575–1.0000. These fixed
synthetic cases do not estimate performance on other recordings.

Score only annotated source windows from the unfocused main block. Exclude
reversals, probes, repeats and windows without an onset key. Match each
reference once to the nearest unused detection within 50 ms. The nine
annotated windows include the same digital silence in two contexts. Pulse
times are burst starts. The quiet tone is steady after the window begins.

The original detector matched all 9 pulse starts with 18 ms mean absolute error.
It returned 29 extra onsets on the quiet tone (about −70.3 dBFS peak) and
zero on both digital silence windows. Pooled precision was 9/38 (23.68%)
and recall was 9/9. No inference about speech, music, writing, audio delivery
to a model or relative model quality follows from this run. No model calls,
external requests or GPU sessions were made. Latency, memory, dropped buffers,
provider usage and human ratings remain unmeasured.

After that finding, the detector began checking the relative positive
spectral change in each channel before peak picking. A replay on the same
fixed windows matched 9 starts, with zero extra or missed onsets and 18 ms
mean absolute error. Separate regressions cover steady quantized tones at
four sample rates, quiet right-channel attacks and opposite polarities.
This is a regression result on known stimuli. Test soft attacks in complex
material and unlabelled recordings before generalizing the 4% threshold.

## Separate local checkpoint probes

With the MOSS extra, a local MOSS-Audio checkout and the corresponding
checkpoint under `weights/`, run from the repository root. Each command
loads a model locally and prints synthetic readings to standard output.

```sh
PYTHONPATH=. python scripts/listening_study_local.py --checkpoint Instruct
PYTHONPATH=. python scripts/listening_study_local.py --checkpoint Thinking
```

The three probes use General with Instruct and Music with Thinking because
the admitted roles differ. Each run checks the actual model receipt and the
private delivery path. In the initial run, 4B Instruct described music on
digital silence. A fully decoded all-zero window now gets a measured silence
summary. A repeat confirmed that summary, while Instruct still assigned a
wrong frequency to the pulses. Thinking identified silence and three pulses
but described the rising sweep as descending. Treat these as observations
of failure modes. The differing prompts and small set cannot rank the models.

## Later qualification requires separate approval

1. Freeze the permitted clips, identities, policy, route, exact model, effort,
   runtime, adapter, budget and stopping rules. Use fresh IDs. Confirm delivery
   again for every combination with the three probes before running cases.
   Require matched input digests, sequence, receipt, effective model and
   distinguishable outputs. Reject rerouting, text-only responses, guessed
   filename evidence or unconfirmed attachments. Keep each subpass and retry
   separately accountable. No subscription or GPU runner is enabled here.
2. For an approved Colab run, check assignments, permitted region and data,
   license, balance, actual burn rate and storage first. Set a compute-unit
   limit and an independent wall-clock stop including setup and idle time.
   Stage only the approved blind subset, synthetic orientation and minimal
   pinned runtime in ephemeral storage. Keep worker and model inside the VM.
   Exclude personal Drive, repository history, credentials, provider logins,
   projects, real identity, answers and private records.
3. Start B with one approved case through the Oída adapter on MOSS 8B Thinking
   after a device, free-memory and decoder check. Review before expanding.
   C requires an independent fit check for Qwen3-Omni 30B-A3B Instruct and the
   stricter runner minimum of 72 GB free. Treat quantization or substitution
   as another experiment. D may join a separately validated Linux host,
   plugin and worker. Verify input digests, returned bus and operation IDs,
   effective model and timeout handling. Keep Mac and real-time checks separate.
4. Checkpoint each item against input, adapter, model, policy and mode. Record
   cold load, preprocessing, first and final response times, peak memory,
   usage, failures and retained receipts. Stop on budget, unknown job state,
   wrong device, mismatch, missing policy, out-of-memory, repeated invalid
   results or insufficient export time. Reconcile the remote job ID before
   retrying. Return only permitted records. Release the VM, verify that its
   assignment is gone and record final consumption. Local exit cannot prove
   teardown.
5. For later writing review, separate event support, source assignment,
   omissions, unsupported claims and calibrated abstentions from signal
   measurements. Have two blinded listeners independently score specificity,
   temporal accuracy, restraint, usefulness and mode fit on a 1–5 scale.
   Anchor 1 to a fabricated event or wrong bus, 3 to a supported but vague
   change and 5 to a useful, correctly timed observation with explicit limits.
   Preserve both ratings and document disagreements. Repeat on withheld
   examples before any role decision. Keep this pilot outside published indices.
