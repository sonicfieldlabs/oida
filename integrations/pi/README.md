# Oída for Pi (local candidate)

`oida integrate pi` stages a native Pi extension and returns its explicit launch
command. It does not modify Pi settings, install globally, read authentication,
start a model or send a message. Start Oída separately, then launch Pi with the
returned `--extension` path. The selected loopback origin is stored beside the
extension. Pi owns provider credentials and conversation retention.

For a workspace owner, launch Pi with the intended `KHIPU_WORKSPACE_ID`.
Set `KHIPU_WORKSPACE_GENERATION` and `KHIPU_WORKSPACE_BINDING` to pin known
values. Pi verifies the workspace, generation and data binding before each
request. A changed owner requires verification and a new extension session.

Use `oida_capabilities` with `include_listening_options: true` for the owner's
presets, selectable modes and model selectors. No inference runs on discovery.
`oida_listen` needs the authorized local `path`, `permission: true` and an
`operation_id`. Choose a `route_preset` (default `basic`), optional
`listening_mode`, one available local `audio_model` selector or legacy
`model_id`, and an optional one-time `focus_question`. The reply defaults to
`response_mode: "summary"`. Choose `"full"` for the complete private reply.
The adapter requests incognito, ephemeral delivery with no memory or audio
retention. Pi file permission grants no external sharing or speech consent.
Set `consent_granted: true` only for an explicitly confirmed input. Each request
defaults to `false`. A summary, a refused operation or a private event with
`retention_allowed: false` cannot serve as a memory or generation input.

Use `oida_operation` to inspect or cancel work.
Choose a stable `operation_id` for each request. Exact retries use the same ID;
changed payloads must use a new ID. The owner refuses duplicate dispatch with an
existing receipt; the adapter returns that receipt without claiming result replay
or payload equivalence. A timeout/cancellation is unconfirmed execution,
never permission to retry automatically. Inspect the receipt before reconciliation.
The owner covenant remains authoritative. Raw reports returned to Pi enter the
host conversation; Oída ephemeral processing does not erase Pi's own history.

The adapter targets the locally verified Pi 0.85.1 extension interface. Existing
Hermes, Claude Code, Codex, OpenCode and OpenClaw adapters retain their independent
host mechanisms. Adapter conformance and stub owner tests do not establish live
provider quality or every host's authenticated UI behavior.
