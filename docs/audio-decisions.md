# Audio decisions: a route chosen from the audio

`route_preset: "auto"` (or `"auto-speech"`, which also allows the speech route) asks an audio decision model on this computer to hear the excerpt before
any model pass, and takes the route its answers point to. The model is
[Qwen-Audio-3.1-Jev-Tiny](https://huggingface.co/FunAudioLLM/Qwen-Audio-3.1-Jev-Tiny): 0.9 billion
parameters, no text output, three kinds of answer (choose among candidates, the probability that a
proposition is true, a level on an ordered scale). Its weights are CC BY-NC-SA 4.0: Oída names them
and never ships them.

## What it decides

Two questions per excerpt (`oida/audio_decisions.py`): whether a person speaks in it, and what it
mostly is (music, an environmental or natural scene, speech, noise or static, a steady tone).

| The audio | The route |
| --- | --- |
| Speech (0.8 or more), with `auto-speech` (or `allow_speech_route`) | `voice` |
| Speech, with `auto` (the default) | `basic`: heard, never transcribed |
| Music (0.6 or more) | `music` |
| An environmental or natural scene (0.6 or more) | `field` |
| Noise, static or a steady tone (0.6 or more) | `signal`: measured DSP facts, no model pass |
| Anything less certain | `basic` |

The decision is kept on the listening event and its record as `audio_route`
(`oida/audio-route/v1`): the answers, the model, the device, the route and the reason, typed
`inferred`. A model that is not configured, not reachable or cannot decide leaves the listening on
`basic`, and the block says why. `/listening/options` offers `auto` only while the model answers,
and reports it under `audio_decisions`.

## The owner's switches

`GET` and `PUT /listening/audio-decisions` (`oida/audio-decision-settings/v1`, kept in Oída's data
folder; changing them needs no restart, and only this computer may change them):

| Switch | Default | What it does |
| --- | --- | --- |
| `enabled` | on | Off: nothing is sent to the model; an `auto` listening takes `basic` and says so |
| `evidence_for_every_listening` | off | On: every listening, whatever its route, is asked too and keeps the answer (`applied: false`) for recursion; its route never changes |
| `every` | 1 | Ask one listening in this many; the others take `basic` (when `auto`) and say they were not asked |

So the model can choose the route before a listening (`auto`), only inform the re-listening
(evidence on, fixed routes), be asked now and then (`every`), or be off, without touching the
presets. `/listening/options` carries the settings with the model's health.

## Which decides what

| | Hears the audio | Where it runs | Good for | Limits |
| --- | --- | --- | --- | --- |
| Jev-Tiny (`auto`, evidence) | yes, the excerpt | this computer, about 0.4 s an answer on the GPU | the kind of sound and whether someone speaks, before or beside a listening | CC BY-NC-SA weights; its speech answer is unreliable on near-silent generated audio; it decides from the audio only, never from what was heard before |
| AKOÚŌ's decider | no: the account and the audio route | this computer, instant, deterministic | the next move by rubric, with the audio's ear where the account is silent | a fixed rubric; it cannot weigh more than the offered moves |
| The local planner (Qwen) | no: records, the akousmata network around them, the audio route | this computer, seconds | reasoning over what was kept and choosing a mode or a move | admitted only after its decision exercises; slower |
| TypeSafe's Jev (`provider:typesafe`) | no: a minimised state | an external API with the owner's credential | typed decisions with calibrated options | the state leaves the computer (the audio route is not sent); it costs per call |

Recursion uses whichever decider the session names; the audio route reaches the local ones.

## In recursion

A circuit's decision context carries the record's view of the decision (`kind`, `confidence`,
`preset`, `primary_ear`, `model`). AKOÚŌ's decider uses it twice: where the account gives the
router nothing to route by, it re-listens with the ear the audio asked for instead of moving on;
and when it checks a focused reading, the audio's ear comes before the router's corrective. A local
planner reads it beside the records; an external decider does not receive it.

## Running the model

The model runs in its own process and environment, so its pinned Transformers never meet Oída's:

```sh
python3.12 -m venv /abs/jev-venv
/abs/jev-venv/bin/pip install torch torchaudio
git clone https://github.com/QwenAudio/Qwen-Audio-Jev /abs/qwen-audio-jev
/abs/jev-venv/bin/pip install -r /abs/qwen-audio-jev/requirements/hf.txt -e /abs/qwen-audio-jev
hf download FunAudioLLM/Qwen-Audio-3.1-Jev-Tiny --local-dir /abs/qwen-audio-3.1-jev-tiny
/abs/jev-venv/bin/python scripts/jev_worker.py --checkpoint /abs/qwen-audio-3.1-jev-tiny \
  --port 5196 --allow-root /abs/oida-data
```

Then start Oída with `OIDA_AUDIO_DECISIONS_URL=http://127.0.0.1:5196`. The worker answers only on
127.0.0.1, reads only files under its allowed roots, and writes nothing. On an Apple-silicon Mac it
runs on the GPU (MPS): about 2.3 GB of GPU memory and about 0.35 s an answer, so about 0.7 s an
excerpt; on the CPU alone it is too slow to use.

## What is not established

The thresholds and the wording of the candidates were set on a handful of clips; the speech answer
was right on all of them, the kind of audio on most. Whether the routes it chooses make listenings
better, and how many model passes it saves, is measured per installation before it becomes a
default.
