# Oída on macOS

## Using the floating listener

1. Start Oída. The shell can start a managed owner on the default loopback address. If a workspace owner asks to pair, check its workspace and generation in Control Center before connecting. A changed binding stops requests. Restart the app to connect to a new owner.
2. Choose a preset and source. General uses the owner's assignments by default. The model menu lists local deployments and can load an installed MOSS checkpoint for the current owner. The choice stays with the listener. Signal runs without a model. Open the preset menu for individual AKOÚŌ modes.
3. For a microphone or system source, choose a duration and select **Allow once** before **Listen**. Next collects only the requested number of frames. To use Past, first select **Arm Past**. This starts a volatile buffer of up to 120 seconds. Listen freezes the frames already available. Changing source or direction, hiding the panel, or disconnecting disarms the buffer.
4. The speech-bubble button opens an optional question for one listen. Closing it clears the draft. The document button opens the owner's global `LISTENING.md` editor. For an owner requiring a bearer token, use the app's native editor. A truncated document is read-only. Copy a conflicting draft before reloading.
5. **Stop** ends collection or asks the owner to cancel work before publication. An operation already committing may finish. A load can be cancelled from the model menu.

The app starts with recording off. Private floating and embedded readings stay separate from background history. Private clips go into the user's temporary directory and the app removes its own file when the request ends. A force quit or machine failure can interrupt cleanup. A separately queued, consented system session can hand its file to the owner's configured retention policy. The app never scans or cleans up old microphone files.

## DAW connection

Select **Enable DAW listener on next daemon launch** in the Oída menu or status menu. This sets `OIDA_DAW_ENABLE=1` for the next owner started by the app. It is off by default. The default local socket is `~/.oida/daw.sock`. An existing environment opt-in and `OIDA_DAW_SOCKET` override are respected. This does not restart a running owner or reconfigure an externally managed process.

## Local verification

Managed startup syncs the checkout's locked MOSS, song identification and
speech privacy dependencies with uv. By default it uses the checkout's
`.venv`. To keep a separate environment, set `UV_PROJECT_ENVIRONMENT` in
the launching process before opening the app. Both sync and startup respect
that directory. The app still needs the Oída checkout and local model files.

From this directory, run `swift build`, `swift test` and `swift build -c release`. Tests use synthetic frames, temporary files and an intercepted HTTP session. They do not start a daemon or request recording permission. A manual check with the signed app is still needed for macOS permission dialogs, real input timing, panel placement and DAW routing.
