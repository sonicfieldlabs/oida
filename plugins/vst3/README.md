# Oída in a DAW

Two private VST3 inserts share a C++20 capture engine, a separate VST3 controller and a native macOS editor. Oída accepts a mono or stereo insert. Oída Multi adds one optional mono or stereo auxiliary input. Both return A unchanged, with zero latency and no tail. They never mix B into the output.

## Try the macOS development bundle

1. Use the matching local Oída checkout and desktop build. In the Oída menu select **Enable DAW listener on next daemon launch**, then start the managed daemon. For a manually managed owner, set `OIDA_DAW_ENABLE=1` before startup. The default socket is `~/.oida/daw.sock`. A running daemon keeps its current configuration.
2. Close the host before installing. Extract the archive and open a terminal in the extracted directory containing both bundles. With Python 3.10 or later, use the following commands for a user-level install. Each upgrade needs a fresh backup path outside the scan directory. Keep the printed backup path.

   ```sh
   destination="$HOME/Library/Audio/Plug-Ins/VST3"
   backup="$HOME/Oida-backups/$(date +%Y%m%d-%H%M%S)"
   echo "$backup"
   python3 stage.py install --source "$PWD" --directory "$destination" --backup "$backup"
   ```

3. Rescan in your VST3 host. Put **Oída** on a track or master. Choose **Connect → Signal → Listen** and play ten seconds. For a model account, choose General, select an installed Instruct checkpoint, and use **Load** before listening. For **Oída Multi**, route a second track to sidechain B and choose Compare. Listen uses no question by default. Check the evidence for the model, pass status and active identity. Digital silence takes precedence over generated descriptions. A partial result means at least one requested model pass could not be confirmed.
4. To undo that install, close the host and run the following command from the same shell, or restore the two variables above using the saved backup path. A changed bundle stops rollback for inspection.

   ```sh
   python3 stage.py rollback --directory "$destination" --backup "$backup"
   ```

These are private, locally signed builds. No installer starts a daemon or changes DAW projects. If the host rejects the build, keep its security settings intact.

## Build and test locally

Use CMake 3.25+, a C++20 compiler, Git and Python 3.10+ for the test peer. On macOS use Xcode or the Command Line Tools. Run these commands in this directory.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel 4
ctest --test-dir build --output-on-failure
```

CMake fetches the [Steinberg VST3 SDK](https://github.com/steinbergmedia/vst3sdk/tree/3cdf9ca5d1f5b1b21e0a86832aa4abe55607bd96) at 3.8.1 build 84 and verifies the SHA-256 of the [nlohmann/json 3.12.0 header](https://github.com/nlohmann/json/tree/v3.12.0). Both dependencies use the MIT license. Keep their notices when redistributing builds. Supply `-DVST3_SDK=/absolute/path/to/vst3sdk` to reuse an SDK checkout with the base, cmake, pluginterfaces and public.sdk submodules. The SDK's automatic plugin link is disabled.

The macOS Makefile build produces `build/VST3/Release/Oida.vst3` and `build/VST3/Release/OidaMulti.vst3`. The build signs these locally with an ad hoc identity. It performs no installation, registration, notarization or launch of Oída. Linux uses the SDK headless module path. The editor currently requires AppKit.

CTest checks each module's metadata and runs Steinberg's validator separately on both. The synthetic test loads both bundles through the SDK host library. It uses a private temporary Unix socket and checks every captured sample against an independently generated signal. No real provider, saved audio, personal workspace, microphone or network access is required at test time.

- The signal matrix covers mono and stereo, float32 and float64, five rates from 44.1 to 192 kHz, in-place and separate output, signed zero, silence flags, zero-frame flushing, irregular blocks, bypass, offline rendering and prefetch.
- Capture cases include stopped transport, Live, Last wrap, rate changes, discontinuities, an oversized block, no owner, a refused grant, a malformed response and cancellation while awaiting a delayed answer.
- Multi cases include A/B swaps, a silent B, unavailable B, different bus widths, three separate instances starting within a block and a missed group offset.
- On macOS the test attaches, resizes, closes and reopens native views, checks the expiring reading and expandable evidence, and submits through the actual controls to the synthetic peer. Simulated external requests exercise both the refusal cases and the one-shot grants. They never leave the test process and its local peer.

For independent host validation run `pluginval --strictness-level 10 --validate "$PWD/build/VST3/Release/Oida.vst3"` and repeat for Multi. This short test suite does not establish long-session CPU or underrun figures, sandbox support, physical DAW routing, external model quality or release readiness.

### Optional smoke test with an existing local owner

Use only a deliberately selected, already running test owner. The host requires both an absolute socket and an explicit opt-in. It sends five seconds of synthetic 48 kHz audio. No account calls are part of this test mode. The normal CTest suite never invokes it.

```sh
export OIDA_DAW_SOCKET=/absolute/path/to/test/daw.sock
export OIDA_DAW_SMOKE=1
build/bin/Release/oida_host --bridge "$PWD/build/VST3/Release/Oida.vst3" signal
build/bin/Release/oida_host --bridge "$PWD/build/VST3/Release/OidaMulti.vst3" signal
# Optional, if the owner reports an installed local Instruct model
build/bin/Release/oida_host --bridge "$PWD/build/VST3/Release/Oida.vst3" basic instruct
```

## Using an insert

**Connect** asks the local owner for available presets, modes, models and shared listening identity. **Load** warms a selected local model. **Signal** uses DSP only. **LISTENING.md** opens the connected owner's settings on loopback when requested. Host channel information and optional A/B aliases stay local.

**Listen** defaults to General and the next ten seconds of playback. The optional question clears after submission. A stopped host waits for playback. **Live** explicitly captures incoming insert samples without requiring a transport clock. **Last** requires a separate **Arm last** action. Once the chosen duration has filled, **Listen last** submits the rolling window and **Disarm** discards it. Closing the editor disarms Last. **Stop** discards an active capture or asks the owner to cancel submitted work. A stop cannot recover material already delivered to a provider.

Multi exposes A, B and Compare. A host activating B means the input is available. Only the host can confirm upstream routing. All-zero samples and a missing input have separate indications.

For a linked comparison, put one insert on each of 2–8 tracks in the same project. Choose **Link** and use a fresh opaque project code of 8–64 letters, digits, underscores or hyphens. Enter a distinct one-based slot, identical total, and the same future project sample on each insert. Use one bus per instance and matching sample rate, duration, preset, mode and local model. Arm each with **Listen** before the transport reaches the chosen sample. The owner must confirm alignment and group completeness. A shared code is a user assertion about the project. VST3 provides no universal project identifier.

An external choice appears only when the owner advertises a qualified Codex or Antigravity deployment and effort. It requires General, a single bus, no group and a rate at or below 48 kHz. **Send audio once** and **Allow possible speech** are independent, initially unchecked controls. **Share question and identity** is optional. Without it the plugin omits the question and the owner must withhold the identity. Each submission consumes its grants. External choices never warm or become defaults.

## Local protocol and safety

- The host must support `IConnectionPoint` in both directions, `IHostApplication::createInstance` for messages and binary attributes. The controller sends `oida.control` and receives `oida.snapshot`, each with a UTF-8 JSON binary attribute named `json`. Only the processor's non-audio worker communicates with the owner. No DAW project value selects a socket, URL, token or owner.
- The worker uses `OIDA_DAW_SOCKET` or `$HOME/.oida/daw.sock`. It checks the socket file's owner and the connected peer UID. An adjacent `.owner` lock allows the daemon to reclaim its own abandoned socket after a crash. Unknown sockets and live owners are left alone. Each connection carries one newline-terminated UTF-8 JSON request and reply. Replies are bounded to 256 KiB. Every request carries `v=1`, `op`, a fresh live `instance_id` and an `operation_id` shared by the steps of a single action. Project restore resets the live session. Replies require matching version, operation and instance. Readings also require a model, explicit non-retention, a matching clock and a listened or partial outcome.
- `discover` establishes or revalidates a session. Subsequent operations include `session`. Only the exact loopback form `http://127.0.0.1:<port>/#settings-listening` can be opened, and only from the document button.
- `prepare` sends integer `sample_rate`, `seconds`, ordered `buses`, a corresponding `channels` object, `route_preset`, and explicit `consent_granted`. Optional fields include `audio_model`, `listening_mode`, `focus_question`, and the linked tuple `group_id`, `group_size`, `group_slot`, `start_sample`. The one-shot external flags `allow_external_audio`, `allow_speech`, and optionally `allow_external_text` can appear only on this request. A successful reply must include a ticket.
- Each capture gets one bounded, preallocated window with a single audio writer and a single worker reader. The worker publishes it only after admission. The audio callback performs no waits, allocations, logging, resampling, file access or IPC. The worker unpublishes before reading and waits for any current block to finish. The rolling buffer is cleared before inference. The limit is 48 MiB of raw samples per request and 64 MiB of reserved windows per loaded plugin module. Serialization needs additional transient memory. Capture stops within the ticket lifetime, at most 115 seconds here. An active capture periodically revalidates the session.
- `listen` sends the ticket, `epoch`, a project `start_sample` when available, and `audio` keyed by A and/or B. Each value is base64 interleaved little-endian float32 at the native rate. Float64 conversion affects only the captured copy. Transport gaps, loops, unexpected block sizes and changed layouts invalidate the window. The worker waits up to 240 seconds for the owner. It never replays an ambiguous request. `cancel` is best effort and late answers cannot replace newer readings.
- A reply must contain a boolean `ok`. The editor displays the returned `reading`, `outcome`, `model_id`, `evidence` or a bounded `error`. The previous successful reading remains labelled during a subsequent failed attempt in the same session. Results expire after five minutes or are cleared on a detected session change, project recall or unload.
- Version 1 project state contains only bypass, duration, preset and sanitized aliases. It excludes audio, history, session and operation identifiers, group codes, grants, model choice, focus, readings, document contents and connection details.
