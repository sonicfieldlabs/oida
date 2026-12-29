# oída

> **Public alpha · Open research release · Local-first · Open-source · Under active development**

Oída (`0.21.0`; see [CHANGELOG.md](CHANGELOG.md) for release history) is a local listening
instrument and agentic gateway for sound files, microphones, system audio, streams, and primary
inscriptions. It combines deterministic signal analysis with optional audio models, keeps
observation separate from interpretation, and remembers a listening only when asked. A sound can
enter Oída, become an inspectable listening event, enter Akousmata as memory, and be heard again
without erasing the earlier account. When separately enabled, GERM can receive an explicit sound,
prompt, or lineage handoff for cultivation.

### Local development builds

The [macOS floating listener](apps/macos/README.md) and the two [VST3 inserts](plugins/vst3/README.md)
use the same owner. DAW listening is opt-in. Start with Signal for a model-free
check, or load an installed Instruct checkpoint for General. A question is optional.
The [standalone agent adapters](docs/agent-listening.md) require separate
qualification and one-time permission. The [listening study](docs/listening-study.md)
describes the synthetic controls and the limits of the evidence. These changes
are under local evaluation and have no published release designation.

### Current capabilities

- **Accountable signal & model listening:** deterministic DSP analysis (model-free), optional local
  MOSS-Audio Instruct and Thinking passes with token/thinking budgets and repetition detection, and
  single-model residency (`OIDA_MOSS_RESIDENT=single` default, `pair` opt-in).
- **Audio decisions & Covenant Gate 1:** Covenant Gate 1 and source SHA verification run strictly at
  the audio boundary before any model pass; near-silent audio (`< -55 dBFS`) routes directly to
  measured signal inspection; an optional local audio-decision model (Qwen-Audio-3.1-Jev-Tiny via
  `scripts/jev_worker.py` on CUDA or MPS) can route `auto` / `auto-speech` under owner switches
  ([audio decisions](docs/audio-decisions.md)).
- **Recursive circuits & held live-window leases:** deterministic routing through AKOÚŌ
  (`akouo-contract` 0.13.2) or an admitted bounded reasoner, circuit declarations
  (`earworm/listening-circuit/v1`), and bounded live-window leases (up to 30 minutes where source
  terms allow, ending with audio deletion and a receipt).
- **Plain-language direction, primary inscriptions & research context:** `POST /reasoning/workspace/direction`
  turns a Spanish or English sentence into a typed order preview without starting execution;
  [Primary inscriptions](docs/representations.md) admit text, notation, MIDI, data, Morse, glyphs,
  and code; [Research context](docs/research-context.md) binds selected Discovery records and local
  passages under bounded recipes.

Oída's owned model path is developed and tested first with the open-source
MOSS-Audio Instruct and Thinking checkpoints. Those local models are the
recommended starting point for model-backed exploration. The gateway contract
remains model-agnostic, the deterministic path needs no model, and hosted
providers are never enabled by default. Packages are distributed via GitHub
releases (not PyPI); installing a release never activates an owner or qualifies
a model.

![Oída dashboard showing a model-free signal listening](docs/assets/oida-dashboard.png)

## Try It Without a Model

The public-alpha path needs no model weights or GPU:

```bash
uv sync --extra dev
uv run oida serve --profile stub
```

Open `http://127.0.0.1:8765`, choose a WAV file, and begin with **Signal**.
On macOS, the MPS gateway also searches an installed `ffmpeg@8` keg before the
active FFmpeg formula. TorchCodec 0.10 needs compatible libraries; FFmpeg 9 alone
is insufficient. Discovery changes only the gateway child environment and does
not install or relink Homebrew packages.

Install `ffmpeg` to use non-WAV files or browser recordings. The stub profile
still performs deterministic DSP; it does not invent a semantic caption.

## What You Can Do

- Listen to files, microphone input, or macOS system output through the web
  dashboard, CLI, REST gateway, MCP server, or native macOS shell.
- Choose a bounded route for general, signal, field, music, voice, recall,
  remember, or deep listening.
- Inspect heard, measured, inferred, interpreted, speculative, and
  undetermined claims separately.
- Treat `heard` as an attributable human listening-pass report; model
  transcripts, events, and captions remain inferred or interpreted, while DSP
  output remains measured.
- Inspect the listening position, actual apertures, auditory scale, evidence
  sources, participants, temporal listening passes, provenance and cuts, route
  decisions, honest absences, and action authority that situate every result.
- Discuss a listening event with a deterministic local reasoner or an
  explicitly enabled model provider while keeping the original event fixed.
- Remember, compare, export, or forget selected events; optionally hand sound,
  prompt, or lineage to GERM when that component is enabled.

## Requirements

| Path | Operating system | Hardware and software |
| --- | --- | --- |
| Model-free service | macOS or Linux | Python 3.12+, `uv`; CPU only; `ffmpeg` for non-WAV input and browser recording |
| Embedded MOSS-Audio 4B | Apple Silicon macOS | Local MOSS-Audio code and weights, PyTorch/MPS; 16 GB minimum and 24 GB unified memory suggested |
| Embedded MOSS-Audio 8B | Apple Silicon macOS | Local MOSS-Audio code and weights; 24 GB minimum and 48 GB unified memory suggested |
| CUDA service | Operator-managed Linux/NVIDIA host | A separately running compatible MOSS-Audio SGLang endpoint |
| Native shell and system audio | macOS 13+ | Swift 5.9/Xcode command-line tools; Screen Recording permission for system output |

Windows is not part of the current tested release matrix. Model memory varies
by checkpoint and runtime; the dashboard reports estimates and compatibility
instead of promising one universal RAM minimum.

## Release Guide

| Question | Where to begin |
| --- | --- |
| How does it work? | [Architecture](docs/architecture.md) and [gateway contract](docs/gateway-contract.md) |
| Where do I define the ear's perspective? | [`LISTENING.md` and the harness](docs/listening-identity.md) |
| How does it connect? | [The Listening Stack](https://sonicfield.org/stack) and [GERM handoff](#stack-compatibility) |
| How do I install the tested models? | [MOSS-Audio setup](docs/model-setup.md) |
| Which models and licenses apply? | [Models and licensing](docs/models-and-licensing.md) |
| What is unfinished? | [Known limitations](#known-limitations) |
| How can I help? | [Contribution guide](CONTRIBUTING.md) |
| How should I cite it? | [CITATION.cff](CITATION.cff) |

The public Python distribution is `sonicfield-oida`; the import package and
commands remain `oida`, `oida-daemon`, and `oida-mcp`. The shorter `oida`
distribution name on PyPI belongs to an unrelated project.

Oída brings the AKOÚŌ listening contract, Earworm provenance protocol, and
Akousmata library behind one agent, CLI, gateway, and install. It can listen
through an optional local engine, including MOSS-Audio plus deterministic DSP,
or harness perception supplied by an audio-capable host. Both paths produce
the same accountable claim structure and optional durable memory. A separate
reasoning layer can discuss those results without rewriting what was heard.

This project was previously named **AEAR**, then **hmm**; it is now **oída**.
The Python package and primary CLI are `oida`; `hmm` and `aear` remain as
backward-compatible command aliases, and every setting reads `OIDA_*` first
with `HMM_*`/`AEAR_*` honored as fallbacks. UI copy uses the accented display
name **oída**.

## What Is Implemented

- **Unified gateway contract** (`oida/gateway/v0.6`) with two honest perception
  paths: Oída-owned audio through `POST /gateway/listen`, and host-owned model
  perception through `POST /gateway/harness`. `GET /gateway` advertises the
  installed AKOÚŌ, Earworm, and Akousmata contracts; `GET
  /gateway/schema/host-perception`, `/gateway/schema/listening-event`,
  `/gateway/schema/listening-context`, and `/gateway/schema/route-outcome`
  publish the integration boundaries while
  leaving AKOÚŌ as the semantic owner of listening context.
- **Separate human memory accounts**: Remember retains the immutable machine
  listening and, when a person supplies a note, creates a distinct human
  Akousma linked by `response_to` (and `same_source_as` only when the source
  identity is verified). Notes are not automatically `heard`; human edits are
  additive revisions in the mounted Akousmata library.
- **Decision-first refusal**: a covenant or input gate that closes before
  perception returns a complete `oida/route-outcome/v0.1` receipt without
  fabricating a listening event, audio asset, or acoustic claim. The
  decision-only Akousma is retained only when explicitly requested.
- **One lifecycle**: `oida start` ensures a singleton background gateway,
  `oida agent` starts it and opens the listening agent, and every stdio MCP
  adapter can ensure/reuse that gateway itself. The same process serves the
  dashboard, REST API, streamable HTTP MCP at `/mcp`, and the complete
  Akousmata navigator at `/library/`.
- **Local host integrations** installed by `oida integrate`: Hermes, Codex,
  Claude, OpenClaw, and OpenCode. Their generated MCP configs are pinned to the active Oída
  runtime, so they do not depend on shell `PATH` or require a second app. Host
  adapters start the gateway without prewarming MOSS; the host-perception path
  stays lightweight until Oída-owned listening actually needs the local model.
- **Remote capture surface** at `/remote`: the daemon serves a responsive
  past/future microphone UI, while network publication and HTTPS termination
  remain outside this repository and under the operator's control.
- FastAPI daemon (default `127.0.0.1:8765`) with task endpoints
  (`/transcribe`, `/events`, `/caption`, `/speech`, `/music`, `/qa`, `/think`,
  `/report`), the listening-event pipeline (`/listen-event`,
  `/listen-event/rerun`), background runtime, SSE state stream, memory,
  conversation, generation, and bridge routes. `GET /api` lists everything.
- Engine profiles: **`mac-mps`** (default; MOSS-Audio-4B on Apple Silicon,
  background prewarm, hot-swappable Instruct/Thinking), **`cuda-server`**
  (loopback SGLang endpoint), and **`stub`** (no model; DSP still listens). Long audio
  is chunked at 45 s per mac-mps pass with overlap dedupe and a
  decode-degeneracy guard that discards token-soup output.
- Deterministic **signal listener**: DSP-only classification (silence /
  speech-like / music-like / tonal / percussive / noise / ambient) with honest
  captions — without a model the evidence level stays `measured_signal`.
- Python DSP: peak/RMS/crest, BS.1770-style LUFS/LRA, silence/clipping,
  zero-crossing, centroid/rolloff/flatness, band energy, onsets/BPM candidate,
  stereo correlation/width/balance. One inspection per file per listen (results
  are memoized on path+mtime).
- **Route presets** scope the MOSS passes: General (id `basic`; one caption
  pass), Signal (DSP-only, instant), Field, Music, Voice, Recall (read-only
  memory comparison), Remember (memory comparison + registration into the
  shared akousmata, AKOÚŌ `/remember`), and Deep (the full report). Preset ids follow
  AKOÚŌ v0.9's portable preset vocabulary (pre-v0.6 ids `environment`/`speech`/
  `memory` still resolve as aliases). Presets come from the AKOÚŌ skill
  registry (`/akouo/skills`) and the dashboard skill manager can deviate per
  listen.
- **Akousmata memory**: remember/list/search/similar/export/forget over local
  JSON traces with deterministic DSP similarity — and every Remember also
  files the listen as an **akousma** in the shared store, so the dashboard's
  Memory rail navigates one library (rename and forget there never delete the
  referenced audio). New records include an Earworm `auditum`: attributable
  report namespaces, temporal passes, provenance, preserved disagreement,
  attributed absence, route decisions, scoped actions, and receipts. Here
  “tokenized” means structured and addressable, never a
  financial token.
- **Listening sessions**: results group into daemon-owned sessions shared by
  every surface — dashboard, floating listener, hotkeys, MCP, and agents file
  into the same active session. `/sessions` covers create/activate/rename/
  archive/restore/delete plus per-result rename/delete and batch remember;
  history persists across restarts, and deleting history removes derived
  references only, never raw audio.
- **Optional GERM handoff** (shared Akousmata store): when GERM is configured,
  three explicit actions after a listen —
  *Sound*, *Prompt*, *Lineage* — persist the listen as an **akousma** in the
  configured store (`AKOUSMATA_PATH`, via Earworm's `py-akousma`) and
  deep-link GERM's `/import` route at the explicitly configured
  `OIDA_GERM_URL`. Without that setting, Oída exposes no handoff target and
  returns `409` rather than inventing a local installation.
  Opt-in song identification (`OIDA_SONGID=1`, ShazamIO) enriches the record's
  `extensions.songid`.
- **Public Sonic Field retrieval**: explicit exact-page, family/identity,
  bounded search and outgoing Lexicon-reference reads use the existing public
  Discovery service. Citations retain source snapshots, coverage, language and
  rights; no query is inferred from private audio. See [public research](docs/research-context.md).
- **Selected local passages**: an explicit metadata catalog binds read-only source
  byte ranges, editions and source ancestry to the shared owner's current uses.
  Private context and its retained responses stay behind current-use checks;
  each inquiry requires fresh selection. See [local research](docs/local-research-context.md).
- **Bounded research recipes**: preview exact selected-context steps and limits,
  then dispatch on the existing queue with durable call reservations, current-use
  checks, cancellation and recovery without replay. One explicit owner-linked
  local re-listen is optional; MCP recipes expose the public-context subset.
  See [recipes and limits](docs/research-recipes.md).
- **Local Sonic Field bridge**: "Explore in the wiki" searches the configured wiki,
  topics, journal, library, paths, research, notes, and labs for related
  concepts, with taxonomy alias normalization and Finder reveal.
- Event-grounded **conversation** (`/conversation/ask`): Oída composes the
  system prompt and covenant-filtered evidence packet, validates a cited
  structured response, and keeps the listening event immutable. Conversation
  can use deterministic local reasoning, Ollama, a user-supplied
  OpenAI-compatible endpoint, Google Gemini, Alibaba Qwen, NVIDIA NIM,
  OpenRouter, or an explicitly enabled Codex, Claude, Hermes, OpenClaw, or
  OpenCode host. Invalid or failed provider output gets one repair attempt,
  then a visible deterministic local fallback.
- **`LISTENING.md` listening identity**: one empty-by-default, local Markdown
  file in Oída's data directory can orient how model-backed interpretive
  listening and grounded dialogue attend, relate, speak, and ask. The shared
  dashboard edits it under Settings → Listening. It remains subordinate to
  evidence, privacy, AKOÚŌ routes, and Covenants; DSP and exact transcription
  stay literal. Every event carries a content-free identity revision and
  application state; hosted ears declare the revision they actually used
  through `oida/host-perception/v0.4`. See [the harness
  contract](docs/listening-identity.md).
- **Model roles and conversation profiles** in the shared dashboard: assign
  separate providers/models to fast perception, deep perception, transcription,
  music analysis, conversation, and targeted re-listening; shape tone, depth,
  initiative, focus, language, and bounded custom instructions without
  overriding evidence or privacy rules. The same panel reports physical RAM,
  estimated peak model memory, runtime compatibility, and untested targets.
  A conversation stays anchored to one event, with up to three comparison
  events added explicitly.
- **Local targeted re-listening**: a reasoner may request at most one focused
  MOSS/audio pass per turn when the original local audio is available and the
  covenant permits it. The new observation is disclosed as derived evidence;
  the original listening result is never changed.
- Prompt-only **generation bridge** (`/generation/*`): derives editable
  creation prompts from listening events; audio rendering is delegated to
  optional adapters, and `relisten` compares generated audio back to source.
- **Portable `.auditum` archives (`v1.0-draft3`)**: the Memory rail and
  `oida memory export-auditum|import-auditum|inspect-auditum` export (redacted
  by default with projection selector), import, and inspect `.auditum` archives
  (`application/vnd.auditum+zip`) using safe DOM rendering. Authorized embedded
  media streams from `/akousmata/auditum/{genesis_id}/media/{media_id}` and the
  mounted `/library/api/auditum/{genesis_id}/media/{media_id}` with audience
  forwarding, HTTP range support, and revocation/forgetting checks. Both
  `/gateway` and `/owner/exchange/capabilities` advertise the active `.auditum`
  capabilities and endpoints.
- **Web dashboard** served by the daemon at `/`: one Listen surface (System /
  Mic / File with past/future direction), the session feed in the center
  (inline rename, tag filters, per-result actions), claims rendered by AKOÚŌ
  category with a sonogram + frequency-energy view of the measured layer,
  opt-in per-listen **Music ID** in Music mode, the Rules (covenant) control,
  light/dark appearance, an activity console, and shared-store memory search.
  Every surface syncs over `/events/stream` (SSE).
- **Native macOS shell** (`apps/macos`, SwiftPM): menu bar extra, a control
  center that embeds the same daemon-served dashboard (WKWebView — web and app
  cannot diverge) behind native titlebar chrome (sidebar toggles, source
  popovers, settings), daemon supervision (a managed daemon stops with the
  app), ScreenCaptureKit system-output tap with permission preflight, and the
  **floating listener** — a borderless, transparent, always-on-top
  listening-result box with a small reactive waveform, an in-place editable
  result title, and share/copy actions; its controls float just outside the
  box and appear on hover. Global hotkeys default to ⌃⌥L (summon the
  listener and listen) and ⌃⌥H (summon it without starting a listen).
- CLI (`oida listen/live/background/memory/chat/sweep/corpus-qa/bench`), `ear`
  and `akoe` helper CLIs, and an official MCP server exposing compact
  `oida_*` listening, harness, memory, and live tools (legacy aliases kept on
  the HTTP compatibility surface).
- A dependency-light test suite that runs without model weights.

## Stack compatibility

**Oída hears. AKOÚŌ structures and routes. Earworm addresses and traces.
Akousmata renders memory. GERM can cultivate.** The first four form the core
[Listening Stack](https://sonicfield.org/stack); GERM is an optional adjacent
component for explicit cultivation handoffs.

| Component | Version / contract | Role in OÍDA |
| --- | --- | --- |
| [AKOÚŌ](https://github.com/sonicfieldlabs/akouo) | `akouo-contract 0.13.2` (pinned) / `akouo/v0.10` | Representation routes and complete-file scoped lifecycle beside the existing listening vocabulary and claim boundaries. |
| [Earworm / Akousma](https://github.com/sonicfieldlabs/earworm) | `akousma 0.13.0` (pinned) / opt-in spec v1.9, listening circuits | Exact representation custody, current shared material uses and returns beside existing audio memory; listening circuits, run memory, and Auditum mapping. |
| [Akousmata](https://github.com/sonicfieldlabs/akousmata) | Pinned `akousmata 0.12.0` | Embedded library and private inscription reader with comparison, selected export, prepared returns, runs, circuits, and `.auditum` archive inspection/playback. |
| [Auditum Record](https://github.com/sonicfieldlabs/auditum-record) | Pinned `auditum 0.3.0` / `v1.0-draft3` (`application/vnd.auditum+zip`) | Portable content-addressed listening archives, `auditum.policy/1` validation, fail-closed `policy_ref` verification, and 5-state reconstructability checks. |
| OÍDA gateway | `sonicfield-oida 0.21.0` / `oida/gateway/v0.6` plus `oida/representation-execution/v1` | Versioned primary-text execution and adoption alongside existing REST, MCP, audio, `.auditum` exchange, and host-perception paths. |
| [GERM](https://github.com/sonicfieldlabs/germ) | Optional owner; no version pinned | Explicit sound, prompt, and lineage handoff when separately installed and enabled; exact environment/owner qualification is separate. |
| [Algophony](https://github.com/sonicfieldlabs/algophony) | Integration; no version pinned | Batch evaluation can consume the same AKOÚŌ reports and Earworm context. |
| [ORAM](https://github.com/sonicfieldlabs/oram) | No version pinned | ORAM recordings and exports can be listened and remembered through the normal file surface; no special adapter is required. |

The versions in this table are the ones this source pins. Each project's current
release is on [listening.md's Stack page](https://listening.md/stack).

## Quick Start

For a guided Oída or complete Listening Stack installation, including host
checks, model choices, storage guidance, downloads, and optional agent
integrations, use the separate installer:

```bash
curl -fsSL https://raw.githubusercontent.com/sonicfieldlabs/listening-stack/main/install.sh | bash
```

Install the **core stack** and optionally add **GERM** in the terminal
assistant. Oída remains
in this repository; the installer only coordinates its source, dependencies,
models, and local configuration.

Prerequisites: Python 3.12+, `uv`, and `ffmpeg` for non-WAV uploads or browser
recordings. From this source workspace, one sync installs Oída together with
the canonical AKOÚŌ, Earworm/akousma, and Akousmata packages:

```bash
uv sync --extra dev
```

Start the model-free service first. Add the `moss` extra only when installing
the separately obtained local MOSS-Audio runtime and weights.

```bash
uv run oida serve --profile stub
uv sync --extra dev --extra moss       # optional embedded MOSS-Audio route
```

The singleton commands can then open the agent or library:

```bash
uv run oida start                         # add --profile stub for model-free use
uv run oida agent
uv run oida agent --library
```

`oida` or `oida serve` still runs the same system in the foreground. The local
dashboard is `http://127.0.0.1:8765`, the library is `/library/`, REST gateway
discovery is `/gateway`, and streamable HTTP MCP is `/mcp`.

Install the local adapters (each host can then start/reuse Oída automatically):

```bash
uv run oida integrate hermes
uv run oida integrate codex
uv run oida integrate claude
uv run oida integrate openclaw
uv run oida integrate opencode
uv run oida doctor
```

Installed adapters retain the selected local runtime paths (data, audio, shared
store, model cache/checkpoints and gateway address), alongside the exact Python
executable. Reinstall an adapter after changing those selections. Only named local
configuration fields are copied; credentials and arbitrary environment variables
are not serialized into plugin manifests. Hosts remain responsible for supplying
any required authentication through their own configuration.

Hermes uses its recorded runtime before searching PATH. An explicit `OIDA_COMMAND`
remains an operator override; a malformed runtime file requires reinstalling the
adapter instead of silently choosing a different installation.

The `/remote` page is the dedicated remote ear: past/future capture with an
on-device ring buffer, optional consent-scoped location, and the akousma
(sound plus listening record) filed into the shared store by the server. OÍDA
does not configure remote-network access; see
`integrations/remote/README.md` for the runtime boundary.

Every listen surface can run under a **listening covenant** — the sovereignty
layer (v0.4, AKOÚŌ v0.7). A covenant is a plain-text declaration (English or
Spanish) of what this ear will not listen to, will release after hearing,
will not reveal, will not retain, will blur, or will refuse at certain hours;
rules the daemon can execute are enforced at its input/content/output/
retention gates, every line it cannot execute is carried verbatim as a
commitment, and withholding lands on the record as counted, attributed
absence, never silence. `Covenant.to_auditum_policy()` compiles active or
matched covenants into schema-valid `auditum.policy/1` documents for fail-closed
non-local `.auditum` export verification, and the retention gate refuses
`reconstructable_spectral`, `invertible_codec_tokens`, and `unknown` feature
references (and `low_res_spectral` when restricted) with HTTP 423 across archive
import, canonical import, exchange reception, outgoing offers, and the mounted
library. Write and activate covenants from the dashboard's
Rules control, `PUT /covenant` + `POST /covenant/activate`, or the
`oida_covenant` MCP tool. The layer is **empty by default**: sovereignty is
opted into, never imposed, and a covenant governs the listener that adopted
it — it protects the listened-to.

Generate a normalized listening event:

```bash
curl -s http://127.0.0.1:8765/listen-event \
  -H 'content-type: application/json' \
  -d '{"path":"/path/to/clip.wav","route_preset":"basic"}'
```

An audio-capable host can keep perception in its own model and send a declared
report to `/gateway/harness`; see [the gateway contract](docs/gateway-contract.md)
for the schema and examples. MOSS is therefore an optimized local backend, not
a requirement for the harness path.

Routed local session, live ring buffer, and background runtime:

```bash
uv run oida listen path/to/clip.wav --command /listen --server http://127.0.0.1:8765
uv run oida live --start && uv run oida live --status <session_id>
uv run oida background status|pause|resume|capture --seconds 10
uv run oida memory list|search "machine hum"|export|forget <trace_id>
uv run oida memory export-auditum <akousma_id> --projection redacted --output clip.auditum
uv run oida memory import-auditum clip.auditum
uv run oida memory inspect-auditum [genesis_id]
```

Run the native macOS shell (builds, stages `apps/macos/dist/oida.app`, launches):

```bash
apps/macos/script/build_and_run.sh
```

If the daemon is offline the shell starts one automatically with the `mac-mps`
profile and stops that managed process again when the app quits (externally
started daemons are never touched). Launch-at-login is available in Settings
and never enabled automatically.

Run the tests and the local release check:

```bash
uv run pytest -q                     # pytest collects the unittest suite
scripts/run_local_checks.sh          # tests + compileall + JS syntax
scripts/run_local_checks.sh release  # + app build, packaging, daemon smoke
```

## The Floating Listener

The macOS shell's floating listener is deliberately **not a window**: a
borderless, transparent, non-activating panel whose visible body is the
listening-result box itself. The latest reading (title and summary) is always
shown; a small reactive waveform sits in the box's corner, driven by the live
signal (system tap or mic) and animating only while something is being heard.

Every control floats just outside the box and fades in on hover: the listening
mode (preset) at the top-left, close at the top-right, and the source switch
(System / Mic / File), direction, Listen/Stop, and control-center buttons in a
row below. The result title edits in place (renaming the session result), and
share/copy actions sit beside the live meter. Grab the box to drag it. It
floats over every Space, never steals focus, and its controls stay out of the
way until you reach for them.

The dashboard's system capture asks the shell for help: the browser cannot hear
macOS output, so `System · Listen` files a capture request that the native
shell claims and fulfills through ScreenCaptureKit (route `display_mix`, the
current process excluded). Raw system audio is written only when a capture is
analyzed, as a temporary WAV under the audio dir, and is cleaned by the
`native_temp_audio_retention` policy (`delete_after_session` by default).

## Engine Profiles

The `mac-mps` adapter expects the official MOSS-Audio repository and local
weights. Follow [MOSS-Audio setup](docs/model-setup.md) for exact checkpoint
downloads. `scripts/run_oida_mps.sh` sets the environment and starts the daemon:

```bash
export OIDA_MOSS_AUDIO_REPO="$PWD/MOSS-Audio"
export OIDA_MOSS_INSTRUCT_MODEL="$PWD/weights/MOSS-Audio-4B-Instruct"
export OIDA_MOSS_THINKING_MODEL="$PWD/weights/MOSS-Audio-4B-Thinking"
export OIDA_MOSS_RESIDENT=single      # hot-swap Instruct/Thinking instead of keeping both resident
export DYLD_LIBRARY_PATH=/opt/homebrew/lib
scripts/run_oida_mps.sh
```

A fresh daemon uses the stub engine. Select `mac-mps` explicitly after provisioning
weights. The daemon and MCP handshake stay cold even with legacy prewarm flags.
Local paths and pinned cache entries are resolved offline. Inspect `/engine/status`
or request a warm-up explicitly from the dashboard.

For multilingual transcription or translation, point `OIDA_SPEECH_CONFIG` at
a local specialist collection with a `deployments` array. Use task `transcribe`,
adapter `openai-whisper` and repository `openai/whisper-small` or
`openai/whisper-medium`. Bind the official local checkpoint, Python environment,
worker, license and verification receipt through the specialist manifest.
Restart after provisioning and check the deployment in `/listening/options`.
For English translation, select that deployment in
`specialist_deployments.transcribe`, include `transcribe` in `specialist_tasks`
and send `speech_task` set to `translate` on `/gateway/listen`. Omit
`speech_language` for automatic detection. Empty results are undetermined.
Other transcription adapters do not take over a translation request.

### Optional specialist listening and cleanup

Use `POST /bioacoustics` or select `specialist` = `bioacoustics` on `/events` for Perch windows. The hop can range from one to five seconds. Select a compatible specialist on `/qa`, `/caption`, `/think`, `/report` or `/music` for a bounded reading. A machine receipt includes the deployment and source windows. The covenant applies before any listening worker starts.

For fixture testing, explicitly set `OIDA_DEEP_MOCK=1` and send this request to `POST /gateway/listen` with a permitted source. Fixtures return no species or semantic observations.

```json
{
  "path": "field.wav",
  "route_preset": "signal",
  "response_mode": "full",
  "specialist_tasks": ["bioacoustics"],
  "specialist_deployments": {"bioacoustics": "mock-perch-v2"}
}
```

Point `OIDA_DEEP_CONFIG` at a JSON specialist collection with a `deployments` array. Use a verified local environment and a matching deployment manifest for each task. The task and default adapter pairs are `bioacoustics` / `perch-v2`, `audio_flamingo` / `audio-flamingo-3`, `music_flamingo` / `music-flamingo-2601`, `omni_3b` / `qwen25-omni-3b` and `omni_7b` / `qwen25-omni-7b`. Restricted deployments require `OIDA_RESEARCH_PROFILE=noncommercial_research`. For an Omni image or video set `OIDA_VISUAL_ROOT` and supply a `visual` object with `kind`, an authorized local `path`, its `sha256` and explicit `consent` set to true.

For `POST /process/handoff`, configure `OIDA_GERM_URL` on loopback. Provide `request_id`, `operation` (harvest, stems or enhance), `source`, `sha256`, `seconds`, `grant` set to `derive-and-retain` and the applicable consent and operation options. For a new reading, also set `OIDA_GERM_OUTPUT_ROOT` to the owner's output directory and choose a `listen_role` such as `target`. The derivative goes through listening admission again. MCP exposes `harvest_isolate_sound`, `oida_listen_deep` and `oida_listen_bioacoustics`.

For optional local analysis set `AKOUSMATA_EMBEDDINGS_CONFIG` and
`OIDA_JUDGES_CONFIG` to verified deployment collections. Restart the owner after
changing profiles. Use `POST /embeddings/index`, `/search` or `/cluster` under
`/embeddings` with an admitted model ID. Use `model_id=mock` for synthetic test
data in a separate space. Audio paths must resolve to eligible library items.
MERT and MuQ weights are limited to noncommercial research.

`POST /judge/aesthetics` and `POST /judge/speech-quality` accept one authorized
asset or an explicit bounded WAV excerpt of up to ten seconds. Speech scoring
reports raw DNSMOS estimates. SNR and SI-SDR require a matching, explicitly
aligned reference. The optional `speech_quality_threshold` on `/transcribe`
checks a library recording first and returns a review recommendation on a low
or undetermined estimate. It leaves the source unchanged.

The same rule applies to local conversation and audio models. Oída can discover
an existing Ollama or OpenAI-compatible endpoint, but it never pulls a model.
The built-in catalog covers MOSS-Audio/Music/Transcribe, MiDashengLM,
MiMo-Audio, Qwen3-Omni, Gemma 3n, Mellow, Gemini 3.5 Flash, Alibaba Qwen Omni,
and NVIDIA Nemotron/OpenRouter presets. The global listening identity lives in
Settings → Listening; provider setup, six-role assignment, prompt profiles,
RAM warnings, and data-sharing permissions live in Reasoning. See
[Reasoning providers and boundaries](docs/reasoning-providers.md).

For CUDA, start the official MOSS-Audio SGLang fork on the same trusted
machine as Oída. This profile sends the absolute file path and the listening
instructions to that local process. Only loopback endpoints are accepted.
Keep both processes and the approved audio together when using a GPU VM.

```bash
export OIDA_SGLANG_BASE_URL=http://127.0.0.1:30000
uv run oida --profile cuda-server
```

The OpenMOSS fork requires its serialized
`Qwen3InstructionInjectionThinkingBudgetLogitProcessor` in addition to
`custom_params` to enforce a thinking-token budget. Set that serialized value
as `OIDA_SGLANG_THINKING_PROCESSOR` when using budgeted `/qa`, `/think`, or
direct-analysis requests. Without it, Oída rejects a budgeted request instead
of reporting a limit that SGLang would silently ignore.

## Privacy Defaults

`oida` is local-first. The daemon binds to `127.0.0.1` by default, enforces
Host/Origin loopback guards, and does not upload audio. Wildcard binds refuse
to start without `OIDA_AUTH_TOKEN`; clients then send
`Authorization: Bearer <token>`.

Persistent data lives in `~/Library/Application Support/oida` on macOS
(`$XDG_DATA_HOME/oida` elsewhere; override with `OIDA_DATA_DIR`); a pre-rename
`hmm` directory is honored so existing memory is not orphaned. Audio captures
and uploads live in `~/Documents/oida/audio` (`OIDA_AUDIO_DIR`). Uploads are
capped at 1 GiB and normalized through ffmpeg. `/raw-audio/status` and
`/raw-audio/wipe` inspect and delete raw upload/live-buffer audio, including
pre-data-dir recordings in the checkout's `uploads/` via `include_legacy`.

When a covenant requires consent, send `consent_granted: true` with each
authorized JSON request. Multipart requests to `/upload`, `/live/ingest`
and `/remote/listen` use the form field `consent_granted=true`. A grant
applies only to the requested action. Limits use measured audio duration
and include Auto route selection. Direct endpoints that return raw model
text refuse requests when the covenant requires filtering. Use
`/gateway/listen` for a structured, redacted account.

Public radio audio is temporary: it is deleted after listening. The one exception is
opt-in and scoped. A station configured with `research_sample` retention and an
operator attestation may keep the exact input a listening heard, when that listening
asks for it. The sample stays local in `<data dir>/research-samples/`, outside the
library, is never exported, and is deleted with a receipt when its retention elapses
(at most 30 days). See [source admission](docs/source-admission.md#research-samples-public-radio-opt-in).

Memory is explicit: events are saved only through `/memory/remember`, the
dashboard's Remember or Add my listening actions, or an explicit GERM handoff.
Incognito events stay out of durable history. A human note is stored as a
separate linked account and never changes the machine account or implies a
`heard` claim.

Reasoning providers are also explicit. The deterministic local provider is the
default; host CLIs and network endpoints remain disabled until the operator
enables one. Conversation reasoners never receive raw audio: external packets
are whitelist-built from covenant-filtered derived evidence, while transcript
and memory content each require a separate opt-in. An assigned cloud audio
model can receive audio only through the additional default-off
**External audio models** permission; incognito and a covenant that withholds
raw audio still block it. Requests use Base64 rather than local paths; larger
NVIDIA inputs use a temporary NVCF asset that is deleted after the request.
Incognito also forces local-only conversation and no
conversation persistence. Credentials are kept in
the macOS Keychain or an available system keyring, with read-only environment
variables as the fallback; they are never written into reasoning settings.

## Known Limitations

- This is a public alpha. Gateway contracts are versioned, but interface and
  workflow details can still change before 1.0.
- Audio-model output can be incomplete or wrong. Claim categories and evidence
  links make those limits visible; they do not make a model infallible.
- The model-free profile measures signal properties but cannot provide a
  reliable semantic account of a recording.
- Long audio is chunked for embedded MOSS-Audio. Boundary deduplication is
  conservative and may miss relationships that span distant chunks.
- Embedded MOSS-Audio currently targets Apple Silicon. The CUDA path requires
  an operator-managed service, and Windows is not in the tested matrix.
- The native macOS app is built locally and is not distributed as a signed,
  notarized installer from this repository.
- Host CLI and cloud providers are optional integrations. Their availability,
  costs, data handling, and model terms are controlled by their operators.
- Oída does not publish a remote endpoint or configure TLS. Exposing the
  service beyond loopback is an operator decision and requires authentication.
- Research samples are unit-tested and were runtime-checked once, on one station in a
  testing workspace (MOSS-Audio 4B Instruct, 10 s windows). They are not signed.
  `raw-audio/wipe` does not remove them; `DELETE /sources/research-samples/{id}` deletes
  one early, with a receipt.

Current limitations are listed above; contribution boundaries are in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Repository Notes

- `docs/native-macos-shell.md` — shell layout, supervision, hotkeys, listener.
- `docs/macos-signing-notarization.md` — Developer ID signing and packaging.
- `docs/akouo-skills.md` / `docs/akousmata-memory.md` — skills and memory.
- `docs/architecture.md` — runtime surfaces, package boundaries, data flow,
  and local-state ownership.
- `docs/listening-identity.md` — `LISTENING.md`, harness precedence, Covenants,
  editing surfaces, and provider boundaries.
- `docs/gateway-contract.md` — lifecycle, host-perception envelope, and local
  integration boundaries.
- `docs/reasoning-providers.md` — prompt ownership, provider setup, model roles,
  evidence boundaries, and host prepare/commit flow.
- `docs/model-setup.md` — exact MOSS-Audio downloads, hardware planning,
  configuration, and verification.
- `docs/models-and-licensing.md` — model attribution, installation boundaries,
  and third-party terms.
- [Runtime dependencies](docs/dependencies.md) — package and optional runtime boundaries.
- `integrations/` — the bundled Hermes, Codex, Claude, OpenClaw, OpenCode, and
  remote adapters.
- CI (`.github/workflows/ci.yml`) runs pytest, compileall, a JS syntax check,
  an isolated Python-wheel install against freshly built canonical dependency
  wheels, the Swift build (including strict concurrency), packaging, and the
  stub daemon release smoke. Development uses canonical sibling sources; the
  Oída distribution declares them as versioned dependencies so they are
  installed as one stack rather than copied into divergent forks. Those
  dependencies must be published to the target package index before a
  public-index Oída release.
- Version tags build, isolate-test, and retain all four Python distributions.
  The PyPI upload job additionally requires the repository variable
  `PYPI_PUBLISH_ENABLED=true` and matching Trusted Publisher records for
  `akouo-contract`, `akousma`, `akousmata`, and `sonicfield-oida`.

Unreleased runtime integration: [apparatus decisions and per-pass provenance](docs/runtime-attribution.md).

Bounded source declarations: [source admission](docs/source-admission.md).

Measured local MOSS runtime and conservative residency decision:
[runtime guide](docs/moss-runtime.md).

Durable owner receipt and record APIs: [owner journal](docs/owner-journal.md).

Unreleased runtime additions: [transposition recipes](docs/transposition-runtime.md),
[receiving-claim expiry](docs/claim-lifecycle.md), and explicit
[capability evidence limits](docs/capability-limits.md).

The unreleased [digital sector and structured-report APIs](docs/digital-sectors.md)
add bounded band-energy measurements and readable accounts of retained evidence.
[Runtime attribution](docs/runtime-attribution.md) documents operator-approved
spectral attempts, prepared-input enforcement and per-pass source provenance.

Independent retained ensembles and local A2 second-report execution are documented
in [ensembles and second reports](docs/ensembles-second-reports.md) (unreleased).

[Retained influence and local record exchange](docs/influence-exchange.md) documents
validated decision traces, negotiated handoff and durable idempotent receipts.

[Akousmata-owned research integration](docs/research-integration.md), included
in the current source/local candidate,
delegates canonical proposals and changed-record reconciliation to the existing
shared service and scheduled watcher.

D5 local integration: [listening-bundles](docs/listening-bundles.md). Unreleased; no automatic publication.

Optional D6 application delivery uses [explicit local approval and ephemeral processing](docs/public-delivery.md). The Oída owner API remains local.

D7 adds the [native Pi adapter](integrations/pi/README.md), staged for an explicit extension launch. Standalone wheels include all six host adapter assets; host credentials and conversations remain host-owned.

### Station aperture integration (0.11.1)

The ordinary `/gateway/listen`, `/gateway/listen-window` and capture requests accept
`aperture` with contract `listeningstack/aperture-request/v1`. The selected route/model
remains intact; native DSP and that route consume one immutable audio excerpt. Read-only
`/sources/agent-native/preview` binds file limits without capture or inference. Capabilities
advertise the portable contract separately from the standalone `native_options` route.

Modes request frequency bands; they do not grant physical or human access. Per-band
measurements retain bin spacing and report unresolved narrow bands explicitly. Requests
for `views` also require an explicit `retention` block (`derivatives_permitted: true`,
`expires_at` Unix seconds, `permission_ref`) plus permitted audio memory. System output,
incognito and temporary-only registrations cannot retain views. Native evidence and the
ordinary listening publish in one Akousmata record; selected audio/derivatives share one
expiry and are not duplicated into the permanent Library directory.

Use Akousma **0.8.1** and Akousmata **0.8.1** or later. The patch floors distinguish the
atomic publication API from earlier local 0.8.0 artifacts. These are local package changes;
rebuild and load the matching packages to update a daemon.

The local inscription worker has separate task admission and complete token framing. See [Local inscription execution](docs/textual-budget.md) for the candidate interface and active-manifest boundary.
