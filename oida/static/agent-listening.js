"use strict";

// Keep the external file, grants and reply out of the main listening session.
function setupAgentListening(owner) {
  const get = key => document.getElementById("agent" + key);
  const target = get("Target"), file = get("File"), focus = get("Focus");
  const consent = get("Consent"), audio = get("Audio"), speech = get("Speech");
  const text = get("Text"), identity = get("Identity"), report = get("Report");
  const status = get("Status"), available = get("Availability");
  const fields = ["harness", "model_id", "deployment_id", "effort"];
  let choices = [], checking = null, active = null;

  function clearGrants() {
    for (const box of [consent, audio, speech, text, identity]) box.checked = false;
    focus.value = "";
  }

  function canSend() {
    return !owner.changed && !checking && !active && choices[target.value] && file.files?.length === 1 &&
      consent.checked && audio.checked && speech.checked &&
      (text.checked || !(focus.value.trim() || identity.checked)) && Array.from(focus.value.trim()).length <= 1800;
  }

  function update() {
    const row = choices[target.value];
    get("Deployment").textContent = row ? "Deployment · " + row.deployment_id : "";
    get("Check").disabled = Boolean(owner.changed || active || checking);
    get("Choices").hidden = get("Send").hidden = choices.length === 0;
    get("Choices").disabled = Boolean(active || checking || !choices.length);
    get("Context").hidden = !text.checked;
    get("Send").disabled = !canSend();
    get("Cancel").hidden = !active;
    get("Cancel").disabled = Boolean(active?.cancelled);
    if (!active && choices.length) {
      status.textContent = Array.from(focus.value.trim()).length > 1800 ? "Limit the question to 1800 characters." : "";
    }
  }

  function reset() {
    checking?.abort();
    active?.controller.abort();
    active = checking = null;
    choices = [];
    target.replaceChildren();
    file.value = "";
    clearGrants();
    report.hidden = true;
    report.textContent = status.textContent = "";
    available.textContent = owner.changed ? OWNER_CHANGED : "Checks existing qualifications offline.";
    update();
  }

  async function checkStatus() {
    if (active || checking || owner.changed) return;
    reset();
    const controller = checking = new AbortController();
    available.textContent = "Checking local qualifications…";
    update();
    try {
      const response = await owner.request("/agent-listening/status", {signal:controller.signal});
      if (!response.ok) throw new Error();
      const info = await response.json();
      if (controller !== checking) return;
      if (info.status !== "ready" || info.allow_external_audio !== true) {
        available.textContent = "External audio is disabled for this owner.";
        return;
      }
      choices = (info.models || []).filter(row => row?.qualified === true &&
        fields.every(key => typeof row[key] === "string" && row[key]) &&
        /^[a-f0-9]{64}$/.test(row.deployment_id)
      ).map(row => Object.fromEntries(fields.map(key => [key, row[key]])));
      available.textContent = choices.length ? "Qualified locally. The owner rechecks availability on submission."
        : "No qualified targets. An operator must qualify a deployment first.";
      target.replaceChildren(new Option("Choose a provider, model and effort", ""));
      choices.forEach((row, index) => {
        target.appendChild(new Option([row.harness, row.model_id, row.effort, row.deployment_id.slice(0, 12)].join(" · "), String(index)));
      });
      target.value = "";
    } catch {
      if (controller === checking) available.textContent = "Local status unavailable. Check the connected Oída owner.";
    } finally {
      if (controller === checking) { checking = null; update(); }
    }
  }

  function render(result, job) {
    const receipt = result?.receipt;
    const operation = "Operation " + job.id;
    if (result?.status !== "completed") {
      const outcome = ["failed", "refused", "timeout", "cancelled"].includes(result?.status) ? result.status : "unconfirmed";
      status.textContent = [outcome, typeof result?.error === "string" && result.error, receipt?.delivery, operation]
        .filter(Boolean).join(" · ");
      return;
    }
    const reading = result.report;
    // A submission acknowledgement alone cannot establish who listened.
    const checks = [
      [receipt?.operation, job.id], [receipt?.delivery, "accepted"],
      [receipt?.effective_model, job.target.model_id], [receipt?.effort, job.target.effort],
      ...fields.map(key => [receipt?.requested?.[key], job.target[key]]),
    ];
    const confirmed = checks.every(([actual, expected]) => actual === expected);
    if (!confirmed || result.error || receipt.error || receipt.rerouted || receipt.submitted !== true ||
        receipt.status !== "completed" || receipt.contract !== "oida/agent-listening/v1" ||
        result.retention_allowed !== false ||
        !Array.isArray(reading?.features) || !reading.features.length ||
        !reading.features.every(row => typeof row?.claim?.statement === "string" && row.claim.statement.trim()) ||
        !Array.isArray(reading.limitations) || !reading.limitations.length ||
        !reading.limitations.every(item => typeof item === "string" && item.trim())) {
      status.textContent = "Reading or target unconfirmed. Check the receipt before retrying. " + operation;
      return;
    }
    status.textContent = ["Completed", job.target.harness, receipt.effective_model, job.target.effort, operation].join(" · ");
    report.textContent = [
      "Model observations",
      ...reading.features.map(row => "• " + row.claim.statement),
      "", "Limits", ...reading.limitations.map(item => "• " + item),
      "", "Deployment · " + job.target.deployment_id,
    ].join("\n");
    report.hidden = false;
  }

  async function send() {
    if (!canSend()) return;
    const source = file.files[0];
    const job = active = {id:crypto.randomUUID(), target:choices[target.value], controller:new AbortController()};
    const body = {
      operation_id:job.id, target:job.target, consent_granted:consent.checked,
      allow_external_audio:audio.checked, allow_speech:speech.checked,
      allow_external_text:text.checked, include_identity:text.checked && identity.checked,
    };
    if (text.checked && focus.value.trim()) body.focus_question = focus.value.trim();
    clearGrants();
    file.value = "";
    target.value = "";
    report.textContent = "";
    report.hidden = true;
    status.textContent = "Checking WAV on this device…";
    update();
    let message;
    try {
      body.wav_base64 = await agentWav(source);
      if (active !== job || job.cancelled) return;
      const url = "/agent-listening/listen";
      job.sent = true;
      status.textContent = "Submitting once · " + job.id;
      const response = await owner.request(url, {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body), signal:job.controller.signal,
      });
      const result = await response.json();
      if (active !== job || job.cancelled) return;
      if (!response.ok) {
        // Never echo validation input, which can contain the complete WAV.
        message = (response.status === 423 ? "Withheld by owner policy" : "Submission unconfirmed") +
          " · HTTP " + response.status + " · " + job.id;
      } else {
        render(result, job);
        message = status.textContent;
      }
    } catch {
      message = job.sent ? "Delivery unconfirmed. Check the receipt before retrying. Operation " + job.id
        : "Choose a valid PCM16 WAV within the stated limits. Nothing was sent.";
    } finally {
      if (active === job && !job.cancelled) {
        active = null;
        update();
        status.textContent = message;
      }
    }
  }

  async function cancel() {
    const job = active;
    if (!job || job.cancelled) return;
    job.cancelled = true;
    job.controller.abort();
    update();
    status.textContent = "Cancelling…";
    let message = "Stopped before submission.";
    if (job.sent) {
      message = "Cancellation unconfirmed. Check operation " + job.id;
      try {
        const response = await owner.request("/operations/" + job.id + "/cancel", {method:"POST"});
        if (response.ok && (await response.json()).cancel_requested === true) {
          message = "Cancellation requested. Prior delivery may have occurred. Operation " + job.id;
        }
      } catch { /* Keep the operation ID for reconciliation. */ }
    }
    if (active === job) {
      active = null;
      update();
      status.textContent = message;
    }
  }

  get("Check").addEventListener("click", checkStatus);
  get("Send").addEventListener("click", send);
  get("Cancel").addEventListener("click", cancel);
  for (const item of [target, file]) item.addEventListener("change", () => {
    clearGrants();
    report.hidden = true;
    report.textContent = "";
    update();
  });
  for (const box of [consent, audio, speech, identity]) box.addEventListener("change", update);
  text.addEventListener("change", () => {
    if (!text.checked) { identity.checked = false; focus.value = ""; }
    update();
  });
  focus.addEventListener("input", update);
  get("Panel").addEventListener("toggle", () => { if (!get("Panel").open) reset(); });
  window.addEventListener("pagehide", reset);
  reset();
  return {reset};
}

// Inspect the original bytes without decoding, resampling or capturing another source.
async function agentWav(file) {
  const invalid = () => { throw new Error("Invalid WAV"); };
  if (!file.size || file.size > 12000000) invalid();
  const bytes = new Uint8Array(await file.arrayBuffer());
  const view = new DataView(bytes.buffer);
  const tag = i => String.fromCharCode(...bytes.subarray(i, i + 4));
  const word = i => view.getUint16(i, true);
  const size = i => view.getUint32(i, true);
  if (bytes.length !== file.size || tag(0) !== "RIFF" || size(4) + 8 !== file.size || tag(8) !== "WAVE") invalid();
  let rate, frame, frames;
  for (let offset = 12; offset < bytes.length;) {
    const type = tag(offset), length = size(offset + 4), start = offset + 8;
    if (start + length > bytes.length) invalid();
    if (type === "fmt ") {
      if (rate || length < 16 || word(start + 14) !== 16) invalid();
      // WAVE_FORMAT_EXTENSIBLE also permits PCM. Check the complete subtype GUID.
      if (word(start) !== 1) {
        const pcm = [1,0,0,0,0,0,16,0,128,0,0,170,0,56,155,113];
        if (word(start) !== 65534 || length < 40 || word(start + 16) < 22 || word(start + 18) !== 16 ||
            !pcm.every((value, i) => bytes[start + 24 + i] === value)) invalid();
      }
      const channels = word(start + 2);
      rate = size(start + 4);
      frame = 2 * channels;
      if (![1, 2].includes(channels) || rate < 8000 || rate > 48000 || word(start + 12) !== frame) invalid();
    } else if (type === "data") {
      if (!rate || frames || !length || length % frame) invalid();
      frames = length / frame;
      if (frames > 60 * rate) invalid();
    }
    offset = start + length + (length % 2);
  }
  if (!frames) invalid();
  // Chunks must be divisible by three so padding appears only at the end.
  const chunks = [];
  for (let i = 0; i < bytes.length; i += 24576) chunks.push(btoa(String.fromCharCode(...bytes.subarray(i, i + 24576))));
  return chunks.join("");
}
