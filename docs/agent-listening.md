# Standalone agent listening

Oída can offer a single external listening operation through either Codex App
Server (GPT-6.3 Astra) or Antigravity ACP (Gemini 4 Neon). Both adapters start
disabled. A local subscription login can send audio outside the machine.
The provider may keep a copy. Only send recordings and context cleared for
that provider. This interface does not install software, sign in, search for
credentials, start a background worker or change the default listener.

The protocols target Codex 0.179.0 and Antigravity 1.6.2 on macOS. These
are compatibility pins. The offline tests give **no live qualification** to
any account, installation or model. Automatic fallback and automatic retries
are disabled. The text-only Codex reasoning provider is independent of these
audio permissions. This package runs without Khipu.

## Check local status

The daemon uses the `agent-listening` subdirectory of its resolved Oída data
directory. For an explicit `OIDA_DATA_DIR`, set `ROOT="$OIDA_DATA_DIR/agent-listening"`.
In **Settings → Listening → External listening**, check local status, choose
a qualified deployment and effort, and select a cleared PCM16 WAV. The dashboard
uses the local administrator routes `GET /agent-listening/status` and
`POST /agent-listening/listen`. It clears permissions on submission. The DAW
uses the same owner via a private socket. A question or identity needs separate
permission to send text. An enabled adapter also requires owner permission for
external audio. Incognito mode or a conflicting covenant blocks delivery.
If the exact deployment, operation and completion cannot be confirmed, check
the usage ledger before considering another request.

Use the same absolute, resolved private directory for every client of this
owner, including the daemon and CLI. Run the following from an environment
with Oída installed. An absent root reports `disabled` and stays absent.

```sh
python -m oida.agent_listening --root "$ROOT" status
```

Status is offline. The enabled list reflects operator configuration and
the models list contains previously approved tuples. A local row cannot
establish current login or binary availability. Every listening operation
rechecks the actual installation and catalog before any audio is handed off.

## Configure and qualify a single target

1. Make a private directory owned by the operator (0700), outside project
   files and web roots. Use a separate owner-only 0600 configuration file
   per enabled adapter, named `codex.json` or `antigravity.json`. Resolve
   symlinks to the trusted native binary, pin its SHA-256 and use the absolute
   path to the existing private file login. The login basename must be
   `auth.json` for Codex or `antigravity-oauth-token` for Antigravity. No
   credential contents belong in Oída settings. Example with illustrative
   operator-chosen ceilings and unfilled paths follows.

   ```json
   {
     "enabled": true,
     "executable": "<absolute native executable>",
     "sha256": "<64 lowercase hexadecimal digits>",
     "auth_file": "<absolute private login file>",
     "calls": 2,
     "audio_ms": 15000,
     "tokens": 64000,
     "tokens_per_turn": 32000,
     "deadline_seconds": 90,
     "approved_probes": []
   }
   ```

   Limits are cumulative for this adapter in this owner directory and include
   synthetic turns. Discovery has no inference turn. A missing file or
   `enabled: false` disables admission. Removing or changing the active
   configuration requests cancellation. Retain the usage database.

2. Only with permission to contact the signed-in service, run the discovery
   command for the selected adapter. It sends no audio or listening text.

   ```sh
   python -m oida.agent_listening --root "$ROOT" discover codex
   ```

   Use `antigravity` for Neon. Each result row names a harness, model,
   deployment digest, exact effort and qualification flag. The adapter pages
   Codex's visible models and checks text, audio and reasoning efforts.
   Antigravity must advertise ACP audio prompt support and the selected
   model-effort variant. A session must confirm both settings. The deployment
   digest binds the adapter revision, hosts, binary digest, protocol version
   and login-file revision. It also incorporates the ChatGPT user and
   workspace or Google subscription tier. ACP does not attest a backend
   account ID or model weights. Replacing the login invalidates the pin.

3. With separate permission for a paid subscription turn, choose a fresh
   opaque operation ID and the exact advertised deployment and effort.

   ```sh
   python -m oida.agent_listening --root "$ROOT" probe codex \
     --deployment-id "$DEPLOYMENT" --effort "$EFFORT" \
     --operation "$PROBE_ID" --allow-synthetic-audio
   ```

   A probe creates its own 4.8-second synthetic signal of eight separated
   high or low pulses. The expected sequence is randomized and withheld
   from the prompt. The probe accepts no external audio, file, question,
   identity or memory. Success requires the exact sequence, matching target,
   successful correlated terminal response and valid usage. This is a
   small signal check with a chance of guessing, not a listening quality
   benchmark. Inspect the receipt. Only after review, add the successful
   operation ID to `approved_probes` in the private configuration.
   A successful probe alone never authorizes a user recording.

4. Verify the same tuple with `status` and, if permitted, fresh discovery.
   A change to the deployment, model or effort needs its own probe and
   approval. The transport revision must be bumped for a protocol, endpoint
   or isolation change. Remove an approved probe ID to revoke it.

## Listen once

For the standalone operator CLI, prepare an owner-only 0600 JSON grant
outside the checkout. Supply exact identifiers and the digest of the
**entire original WAV**, including any tags. Replace all placeholders.
Use a new operation ID for each newly authorized listening. The model ID
for Antigravity is `gemini-4-neon`.

```json
{
  "operation": "operation-123",
  "source_id": "source-42",
  "bus_id": "bus-1",
  "source_sha256": "<64 lowercase hex digits>",
  "harness": "codex",
  "model_id": "gpt-6.3-astra",
  "deployment_id": "<copy exactly from discovery>",
  "effort": "medium",
  "allow_external_audio": true,
  "allow_speech": true
}
```

```sh
python -m oida.agent_listening --root "$ROOT" listen --grant "$GRANT" --wav "$WAV"
```

Identifiers are 1–120 ASCII characters, starting with a letter or digit,
followed by letters, digits, dots, underscores or hyphens. Use opaque IDs
without names or labels. The CLI rereads the grant before submission and
disclosure. Keep it protected. It may contain private text. The CLI emits
the transient report to stdout. Avoid shared terminals and automatic logs.

All recordings require audio and speech permission, even if expected to be
silent. Optional `focus_question` (1,800 characters) and `identity` (4,000)
require `allow_external_text: true`. Optional `memory` (8,000) needs both
that permission and `allow_external_memory: true`. No file, project name,
transcript, bus label, path, identity or prior account is added by default.
Only deliberately supplied text travels. Treat it as untrusted context.

Only mono or stereo PCM16 WAV at 8–48 kHz, up to 60 seconds and 12,000,000
bytes, is accepted. Oída decodes the frames and packs them in a clean
WAV at the original rate and channel count. This preserves an independent
native measurement path. Codex gets a single inline WAV data URL. ACP gets
one native audio block. Each goes to a fresh private sandbox with no
inherited tools, general shell, project access or direct external sockets.
A loopback CONNECT relay permits only the adapter's fixed TLS destinations.
The temporary home and any local session database are removed at exit.

## Owner API

```python
from oida.agent_listening import AgentListening, ListeningRequest

service = AgentListening(private_root)
request = ListeningRequest.model_validate(grant)
result = service.listen(request, wav_bytes, authorize=owner_check, cancelled=stop_event.is_set)
```

Use a worker thread for these synchronous methods. `status()` is passive.
`discover(harness, *, cancelled=...)` requires a deliberate operator action.
Keep `probe` and reconciliation under local operator control. The caller
must supply a trusted, idempotent `owner_check(request)` that returns
exactly `True` only for a currently authorized operation, owner, source,
bus, digest, target, effort and included context. Recheck Covenant, consent,
speech policy, permitted duration and grant expiry. Validate actual frames
before calling. An HTTP body or plugin state cannot itself confer authority.
The check runs before launch, just before handoff and before disclosure.
A callback exception denies the operation. Signal cancellation explicitly
when an asynchronous caller or session disconnects.

Return fields are `status`, `error`, `receipt` and `report`. A completed
ordinary listen includes an offline-validated AKOÚŌ agent report. Oída
supplies identity and evidence references. Claims are informational.
A refusal, cancellation, timeout or failure has no report. A receipt
distinguishes no submission, attempted handoff and protocol acceptance.
An accepted prompt does not prove how a provider used each input.
The response includes original, submitted and decoded-frame digests,
sample facts, identity digest if supplied, requested and confirmed target,
correlation IDs, terminal state and usage when available. Rejected partial
messages, tools, mismatched IDs or model changes never become a reading.
Keep this result in the requesting session only.

## Accounting and recovery

The private SQLite ledger keeps operation IDs, target and qualification
references, protocol identifiers, duration, status and subscription usage.
It omits audio, source and bus identifiers, content digests, context and
report text. The operation ID is burned before launch. A durable reservation
is committed before the first possible write of audio. A reported token
overrun is recorded at full usage and the reading is withheld. The token
limit controls admission and acceptance. These protocols do not impose a
hard generation limit on the remote provider.

```sh
python -m oida.agent_listening --root "$ROOT" receipt "$OPERATION"
```

An interrupted, lost or unconfirmed submission can retain a `pending` or
`held` reservation. This blocks another submission on the same adapter.
Cancellation requests a protocol interrupt when the necessary IDs are
known and stops the local process. Remote completion and billing may still
be unknown. Do not resubmit a lost turn. Only after independently confirming
a terminal outcome and reported usage with the provider, the operator can
settle that reservation locally.

```sh
python -m oida.agent_listening --root "$ROOT" reconcile "$OPERATION" \
  --confirmed-terminal --reported-tokens "$TOKENS"
```

Reconciliation refuses a live sender. It preserves the original outcome,
never produces a reading, never qualifies a target and never reopens an
operation ID. When the outcome is uncertain leave the reservation held.
