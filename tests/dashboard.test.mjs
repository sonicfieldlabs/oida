// Exercise the actual dashboard entry point without a browser, server, hardware or user state.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import vm from "node:vm";

const ownerSource = readFileSync(new URL("../oida/static/owner.js", import.meta.url), "utf8");
const agentSource = readFileSync(new URL("../oida/static/agent-listening.js", import.meta.url), "utf8");
const source = readFileSync(new URL("../oida/static/app.js", import.meta.url), "utf8");
const html = readFileSync(new URL("../oida/static/index.html", import.meta.url), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));
const reply = (value, status = 200) => new Response(JSON.stringify(value), {status});
const selector = {provider_id: "oida_moss", model_id: "instruct", deployment_id: "audio-a"};
const options = {
  controls: {selectable_modes: ["example-mode"], modes: ["unsupported-mode"]},
  route_presets: ["basic", "signal", "new-route", "remember"].map(id => ({id, name:id, skill_ids:[]})),
  models: [
    {id:"local", name:"Local", installed:true, available:true, audio_model:selector},
    {id:"remote", name:"External", available:true, audio_model:{...selector, provider_id:"remote", deployment_id:"remote"}},
    {id:"missing", installed:false, available:false},
  ],
};

class Element {
  constructor(text = "", value = "") {
    Object.assign(this, {textContent:text, value, dataset:{}, children:[], listeners:{}, hidden:false,
      checked:false, disabled:false, style:{setProperty() {}},
      classList:{add() {}, remove() {}, toggle() {}, contains() { return false; }}});
  }
  addEventListener(event, fn) { (this.listeners[event] ??= []).push(fn); }
  async fire(event) { for (const fn of this.listeners[event] || []) await fn({target:this}); }
  appendChild(item) { this.children.push(item); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  get options() { return this.children; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  setAttribute(key, value) { this[key] = value; }
  removeAttribute(key) { delete this[key]; }
  focus() { this.focused = true; }
  scrollIntoView() { this.scrolled = true; }
  scrollTo() {}
  close() { this.open = false; }
}

function dashboard({hash = "", native = false, read, write, warm, listen, agent, auditum, checkOwner} = {}) {
  const owner = {contract:"centaur/owner-identity/v1", owner:"oida", mode:"workspace",
    workspace_id:"fixture", generation:"g1", binding:"a".repeat(64)};
  const identity = {text:"", sha256:"b".repeat(64), document_sha256:"c".repeat(64),
    truncated:false, max_characters:2, path:"/fixture/LISTENING.md"};
  const calls = [], messages = [];
  const elements = {};
  for (const [, tag, id] of html.matchAll(/(<[^>]*\sid="([^"]+)"[^>]*>)/g)) {
    const element = elements[id] = new Element();
    element.id = id;
    element.hidden = /\shidden\b/.test(tag);
  }
  const document = new Element(), window = new Element();
  const directions = ["past","future"].map(direction => Object.assign(new Element(), {dataset:{direction}}));
  document.body = new Element();
  document.documentElement = new Element();
  document.getElementById = id => elements[id] || null;
  document.createElement = () => new Element();
  document.querySelectorAll = query => query === ".direction-button" ? directions : [];
  document.querySelector = query => query.startsWith(".source[") || query === ".shell" ? new Element() : null;
  window.location = new URL("http://127.0.0.1:8765/" + hash);
  window.matchMedia = () => ({matches:false});
  window.history = {replaceState() { window.location.hash = ""; }};
  window.__oidaNative = native;
  window.webkit = {messageHandlers:{oidaShell:{postMessage(message) { messages.push(structuredClone(message)); }}}};
  const fetch = async (url, opts) => {
    calls.push({url, ...opts});
    if (url === "/owner/identity") return checkOwner ? checkOwner(owner) : reply(owner);
    if (auditum && url.startsWith("/akousmata/auditum/")) return auditum(url, opts);
    if (agent && (url.startsWith("/agent-listening/") || url.startsWith("/operations/"))) return agent(url, opts);
    if (url === "/listening") {
      if (opts.method === "PUT") return write ? write(opts) : reply({...identity, text:JSON.parse(opts.body).text});
      return read ? read(identity) : reply(identity);
    }
    if (url === "/listening/options") return reply(options);
    if (url === "/engine/warm-selection") return warm ? warm(opts) : reply({status:"ready", model_id:"instruct"});
    if (url === "/listen-event") return listen ? listen(opts) : reply({outcome:"refused", listening_event:null,
      route_outcome:{decisions:[{reason:"Withheld"}], receipt:{recovery:"Check consent"}}});
    if (url.startsWith("/reasoning/")) return reply({},503);
    return reply({});
  };
  const context = vm.createContext({
    window, document, fetch, crypto, URL, Headers, AbortController, Blob, FormData, btoa, Option:Element, EventSource:class {},
    localStorage:{getItem() {}, setItem() {}}, navigator:{mediaDevices:{enumerateDevices:async () => []}},
    setInterval() {}, setTimeout() {}, clearInterval() {}, clearTimeout() {}, requestAnimationFrame(fn) { fn(); },
  });
  vm.runInContext(ownerSource, context, {filename:"owner.js"});
  vm.runInContext(agentSource, context, {filename:"agent-listening.js"});
  vm.runInContext(source, context, {filename:"app.js"});
  const run = code => vm.runInContext(code, context);
  return {owner, identity, calls, messages, directions, window, run, elements, ui:run("ui"), state:run("state")};
}

test("switching audience during the initial inspection never fetches the old audience's media", async () => {
  const pending = [];
  const d = dashboard({auditum:(url, {signal}) => new Promise(resolve => pending.push({url, signal, resolve}))});
  await flush();
  const audience = d.ui.memoryAuditumAudience;
  audience.value = "owner";
  const initial = d.run('openAuditum("first")');
  await flush();
  audience.value = "public";
  await audience.fire("change");
  await flush();
  assert.deepEqual(pending.map(r => r.url), [
    "/akousmata/auditum/first?audience=owner", "/akousmata/auditum/first?audience=public",
  ]);
  assert.equal(pending[0].signal.aborted, true);
  const archive = name => reply({akousma_id:name, media:[
    {playable:true, media_url:"/akousmata/auditum/first/media/clip?audience=" + name},
  ]});
  pending[1].resolve(archive("public"));
  await flush();
  pending[0].resolve(archive("owner"));
  await initial;
  await flush();
  assert.deepEqual(pending.slice(2).map(r => r.url), ["/akousmata/auditum/first/media/clip?audience=public"]);
  assert.equal(d.elements.akousmataTitle.textContent, "public");

  const media = d.elements.akousmataDetail.children.at(-1);
  const audio = media.children.at(-1);
  audience.value = "research";
  await audience.fire("change");
  await flush();
  assert.equal(pending[2].signal.aborted, true);
  assert.equal(pending[3].url, "/akousmata/auditum/first?audience=research");
  pending[3].resolve(reply({akousma_id:"research"}));
  pending[2].resolve(new Response("late audio"));
  await flush();
  assert.equal(audio.src, undefined);
  assert.equal(d.elements.akousmataTitle.textContent, "research");
});

test("switching audience during media owner verification cancels the queued fetch", async () => {
  let waitForOwner = false, release;
  const d = dashboard({
    checkOwner:owner => waitForOwner ? new Promise(resolve => {
      release = () => resolve(reply(owner));
    }) : reply(owner),
    auditum:url => {
      if (url.endsWith("?audience=owner")) {
        waitForOwner = true;
        return reply({media:[{playable:true, media_url:"/akousmata/auditum/a/media/clip"}]});
      }
      return reply({akousma_id:"public"});
    },
  });
  await flush();
  d.ui.memoryAuditumAudience.value = "owner";
  await d.run('openAuditum("a")');
  d.ui.memoryAuditumAudience.value = "public";
  await d.ui.memoryAuditumAudience.fire("change");
  release();
  await flush();
  assert.equal(d.calls.some(c => c.url.includes("/media/")), false);
  assert.equal(d.elements.akousmataTitle.textContent, "public");
});

test("late archive and media errors cannot replace a newer archive or reopen a closed view", async () => {
  const pending = [];
  const d = dashboard({auditum:(url, {signal}) => new Promise((resolve, reject) => {
    pending.push({signal, resolve, reject});
  })});
  await flush();
  const first = d.run('openAuditum("first")');
  await flush();
  const second = d.run('openAuditum("second")');
  await flush();
  pending[1].resolve(reply({akousma_id:"second", media:[
    {playable:true, media_url:"/akousmata/auditum/second/media/clip"},
  ]}));
  await second;
  await flush();
  const media = d.elements.akousmataDetail.children.at(-1);
  const count = media.children.length;
  pending[0].reject(new Error("late inspection"));
  await first;
  assert.equal(d.elements.akousmataTitle.textContent, "second");
  const third = d.run('openAuditum("third")');
  await flush();
  d.run("showListeningView()");
  pending[2].reject(new Error("late media"));
  pending[3].reject(new Error("closed inspection"));
  await third;
  await flush();
  assert.equal(media.children.length, count);
  assert.equal(d.elements.akousmataModal.hidden, true);
  assert.equal(pending[3].signal.aborted, true);
  await d.ui.memoryAuditumAudience.fire("change");
  await flush();
  assert.equal(pending.length, 4);
});

test("initial deep link, loading guard and truncated read-only preview with full path", async () => {
  let finish;
  const d = dashboard({hash:"#settings-listening", read:identity => new Promise(resolve => {
    finish = () => resolve(reply({...identity, text:"ab", truncated:true}));
  })});
  await flush();
  assert.equal(d.ui.settingsPage.hidden, false);
  assert.equal(d.elements["settings-listening"].scrolled, true);
  assert.equal(d.ui.listeningIdentityText.focused, true);
  assert.equal(d.ui.listeningIdentitySave.disabled, true);
  assert.equal(d.ui.listeningIdentityText.readOnly, true);
  await d.run("saveListeningIdentity()");
  finish();
  await flush();
  assert.equal(d.ui.listeningIdentityText.value, "ab");
  assert.equal(d.ui.listeningIdentityText.readOnly, true);
  assert.match(d.ui.listeningIdentityNote.textContent, /Read-only.*fixture\/LISTENING.md/);
  await d.run("saveListeningIdentity()");
  assert.equal(d.calls.filter(c => c.method === "PUT").length, 0);
});

test("hashchange opens editor, counts Unicode, pins full and active revisions and preserves a 409 draft", async () => {
  assert.doesNotMatch(html, /<textarea id="listeningIdentityText"[^>]+maxlength/);
  const d = dashboard({write:() => reply({detail:"stale"},409)});
  await flush();
  d.window.location.hash = "#settings-listening";
  await d.window.fire("hashchange");
  await flush();
  assert.equal(d.ui.settingsPage.hidden, false);
  const field = d.ui.listeningIdentityText;
  field.value = "🍃🍃🍃";
  await field.fire("input");
  assert.equal(d.ui.listeningIdentitySave.disabled, true);
  field.value = "🍃🍃";
  await field.fire("input");
  assert.equal(d.ui.listeningIdentityCount.textContent, "2 / 2");
  await d.ui.listeningIdentitySave.fire("click");
  const saved = d.calls.find(c => c.method === "PUT");
  assert.deepEqual(JSON.parse(saved.body), {text:"🍃🍃", expected_document_sha256:d.identity.document_sha256,
    expected_sha256:d.identity.sha256});
  assert.equal(saved.headers.get("X-Khipu-Workspace"), "fixture");
  assert.equal(saved.headers.get("X-Khipu-Generation"), "g1");
  assert.equal(saved.headers.get("X-Khipu-Binding"), d.owner.binding);
  assert.equal(saved.redirect, "error");
  assert.equal(field.value, "🍃🍃");
  assert.equal(d.ui.listeningIdentitySave.disabled, true);
  assert.match(d.ui.listeningIdentityNote.textContent, /draft is preserved/);
  await d.run("refreshListeningIdentity()");
  assert.equal(field.value, "🍃🍃");
  assert.equal(d.ui.listeningIdentitySave.disabled, true);
});

test("suffix-only changes invalidate a draft, legacy revisions still support empty saves", async () => {
  const d = dashboard();
  await flush();
  const field = d.ui.listeningIdentityText;
  field.value = "x";
  await field.fire("input");
  d.identity.document_sha256 = "d".repeat(64);
  await d.run("refreshListeningIdentity()");
  assert.equal(field.value, "x");
  assert.equal(d.ui.listeningIdentitySave.disabled, true);
  delete d.identity.document_sha256;
  d.identity.text = "a";
  await d.run("refreshListeningIdentity(true)");
  field.value = "";
  await field.fire("input");
  await d.ui.listeningIdentitySave.fire("click");
  assert.deepEqual(JSON.parse(d.calls.find(c => c.method === "PUT").body), {text:"", expected_sha256:d.identity.sha256});
});

test("owner changes fail closed for mutations and cross-origin requests receive no headers", async () => {
  const d = dashboard();
  await flush();
  await assert.rejects(d.run('post("https://invalid.example/path", {})'), /connected owner/);
  d.owner.generation = "different";
  await assert.rejects(d.run('post("/upload", {})'), /owner changed/);
  d.owner.generation = "g1";
  await assert.rejects(d.run('post("/upload", {})'), /owner changed/);
  assert.equal(d.calls.some(c => c.method || c.url.includes("example")), false);
  assert.equal(d.ui.listeningIdentityText.readOnly, true);
});

test("native consent, focus and exact model apply to one gesture, never to sync or stop", async () => {
  const d = dashboard({native:true});
  await flush();
  assert.deepEqual(Array.from(d.state.presets, p => p.id), ["basic", "signal", "new-route"]);
  assert.deepEqual(d.ui.listeningMode.options.map(o => o.value), ["", "example-mode"]);
  assert.ok(d.ui.audioModel.options.find(o => o.value === "remote").disabled);
  assert.ok(d.ui.audioModel.options.find(o => o.value === "missing").disabled);
  assert.ok(!d.calls.some(c => c.method === "POST"));
  await d.ui.listenButton.fire("click");
  assert.ok(!d.messages.some(m => m.action === "listen"));
  d.ui.audioModel.value = "audio-a";
  d.ui.listeningMode.value = "example-mode";
  await d.ui.focusToggle.fire("click");
  d.ui.focusQuestion.value = "  Which pulse? ";
  d.ui.captureConsent.checked = true;
  await d.ui.listenButton.fire("click");
  const message = d.messages.find(m => m.action === "listen");
  assert.equal(message.consentGranted, true);
  assert.equal(message.focusQuestion, "Which pulse?");
  assert.equal(message.listeningMode, "example-mode");
  assert.deepEqual(message.audioModel, selector);
  assert.equal(d.ui.focusQuestion.value, "");
  assert.equal(d.ui.captureConsent.checked, false);
  assert.equal(d.run('nativeSelectionMessage("sync").focusQuestion'), undefined);
  await d.ui.listenButton.fire("click");
  assert.equal(d.messages.at(-1).action, "stop");
  assert.equal(d.messages.at(-1).consentGranted, undefined);
  d.state.preset = "signal";
  d.ui.captureConsent.checked = true;
  await d.ui.listenButton.fire("click");
  assert.equal(d.messages.at(-1).focusQuestion, "");
  assert.equal(d.messages.at(-1).audioModel, null);
});

test("native future capture refuses a changed owner before the shell receives consent", async () => {
  const d = dashboard({native:true});
  await flush();
  d.run('applyDirectionSelection("future", false)');
  d.ui.captureConsent.checked = true;
  d.owner.generation = "g2";
  await d.ui.listenButton.fire("click");
  assert.ok(!d.messages.some(m => m.action === "listen"));
  assert.equal(d.ui.captureConsent.checked, false);
  assert.match(d.ui.listenStatus.textContent, /owner changed/);
});

test("native latestReading remains private across automatic session refresh", async () => {
  const d = dashboard({native:true});
  await flush();
  const latestReading = {id:"private-one", aggregate:{title:"Reading", short_summary:"One pulse"},
    listening_plan:{requested_preset:"auto", resolved_preset:"basic", pass_status:{caption:"partial"}},
    listening_identity:{application:"unobservable"}, apparatus:{model_ids:["local-a"]}};
  d.window.oidaNativeState({phase:"result", eventId:latestReading.id, latestReading});
  assert.equal(d.state.lastEventId, "private-one");
  assert.match(d.ui.resultEntries.innerHTML, /One pulse/);
  assert.match(d.ui.resultBody.innerHTML, /Requested preset.*auto.*Resolved preset.*basic.*partial.*local-a.*unobservable/);
  assert.equal(d.state.sessions.length, 0);
  assert.equal(d.state.phase, "idle");
  await d.run("refreshHistory()");
  assert.equal(d.state.lastEventId, "private-one");
  assert.equal(d.calls.filter(c => c.method === "POST").length, 0);
});

test("a bounded reading labels requested and actual deployments separately and escapes their names", async () => {
  const d = dashboard();
  await flush();
  const event = {id:"view", representation:"bounded_excerpt", reading:"Two pulses", pass_provenance:[
    {role:"caption", requested_audio_model:selector, actual_audio_model:{...selector, deployment_id:"<another>"}},
    {role:"failed", requested_audio_model:selector},
  ]};
  d.run(`renderPrivateReading(${JSON.stringify(event)})`);
  assert.match(d.ui.resultEntries.innerHTML, /Two pulses/);
  assert.match(d.ui.resultBody.innerHTML, /caption requested.*audio-a.*caption actual.*&lt;another&gt;.*some details omitted/);
  assert.doesNotMatch(d.ui.resultBody.innerHTML, /<another>|failed actual/);
});

test("load targets one installed MOSS selector and rejects mismatched receipts", async () => {
  for (const valid of [true, false]) {
    const d = dashboard({warm:() => reply({status:"ready", model_id:valid ? "instruct" : "thinking"})});
    await flush();
    d.ui.audioModel.value = "audio-a";
    await d.ui.audioModel.fire("change");
    assert.equal(d.ui.loadSelection.hidden, false);
    await d.ui.loadSelection.fire("click");
    const writes = d.calls.filter(c => c.method === "POST");
    assert.equal(writes.length, 1);
    assert.equal(writes[0].url, "/engine/warm-selection");
    const body = JSON.parse(writes[0].body);
    assert.deepEqual(body.audio_model, selector);
    assert.match(body.operation_id, /^[a-z0-9-]{36}$/);
    assert.equal(!!d.state.audioModels.get("audio-a").loaded, valid);
  }
});

test("standalone browser blocks private system and Past, sends one consent to upload and listen, preserves refusals", async () => {
  const d = dashboard();
  await flush();
  assert.equal(d.directions[0].disabled, true);
  await d.ui.listenButton.fire("click");
  assert.match(d.ui.listenStatus.textContent, /Private system capture is unavailable/);
  assert.ok(!d.calls.some(c => c.method === "POST"));
  d.window.oidaSelectSource("file");
  d.ui.captureConsent.checked = true;
  await d.ui.focusToggle.fire("click");
  d.ui.focusQuestion.value = "One time";
  d.ui.audioModel.value = "audio-a";
  d.ui.listeningMode.value = "example-mode";
  for (let i = 0; i < 2; i++) {
    await d.run('uploadAndAnalyze(new Blob(["fixture"]), "fixture.wav", "file")');
    const [uploaded, listened] = d.calls.filter(c => c.method === "POST").slice(-2);
    assert.equal(uploaded.url, "/upload");
    assert.equal(uploaded.body.get("consent_granted"), i === 0 ? "true" : "false");
    assert.equal(listened.url, "/listen-event");
    const body = JSON.parse(listened.body);
    assert.equal(body.consent_granted, i === 0);
    assert.equal(body.focus_question, i === 0 ? "One time" : undefined);
    assert.deepEqual(body.audio_model, selector);
    assert.equal(body.listening_mode, "example-mode");
    assert.match(d.ui.listenStatus.textContent, /Withheld Check consent/);
  }
  assert.equal(d.state.lastEvent, null);
});

test("leaving during microphone permission closes the late stream without upload", async () => {
  const d = dashboard();
  await flush();
  d.run('applySourceSelection("mic"); navigator.mediaDevices.getUserMedia = () => new Promise(done => window.finish = done)');
  d.ui.micDevice.selectedOptions = [];
  d.ui.captureConsent.checked = true;
  const capture = d.ui.listenButton.fire("click");
  await flush();
  await d.window.fire("pagehide");
  let stopped = false;
  d.window.finish({getTracks:() => [{stop() { stopped = true; }}]});
  await capture;
  assert.equal(stopped, true);
  assert.equal(d.calls.filter(c => c.method === "POST").length, 0);
  assert.equal(d.ui.captureConsent.checked, false);
});

test("an owner can withhold retention of a full event without losing the inline result", async () => {
  const full = {id:"withheld", privacy_mode:"session", raw_audio_policy:"external_ref", listening_context:{},
    listening_provenance:{}, source:{}, segment:{}, aggregate:{short_summary:"One pulse"}, routes:[]};
  const d = dashboard({listen:() => reply({listening_event:full, retention_allowed:false})});
  await flush();
  d.run('applySourceSelection("file")');
  await d.run('analyzePath("fixture.wav", "path")');
  assert.match(d.ui.resultEntries.innerHTML, /One pulse/);
  assert.equal(d.state.sessions.length, 0);
  assert.equal(d.state.lastEvent.retention_allowed, false);
  await d.run("rememberReading(state.lastEvent)");
  assert.deepEqual(d.calls.filter(c => c.method === "POST").map(c => c.url), ["/listen-event"]);
});

test("summary, private or explicitly withheld events have no retention actions", async () => {
  const d = dashboard();
  await flush();
  const full = {id:"id", privacy_mode:"session", raw_audio_policy:"external_ref", listening_context:{},
    listening_provenance:{}, source:{}, segment:{}, aggregate:{}, routes:[]};
  assert.equal(d.run(`canRetainEvent(${JSON.stringify(full)})`), true);
  for (const changes of [{privacy_mode:"incognito"}, {retention_allowed:false}, {representation:"summary"},
    {representation:"bounded_excerpt"}, {listening_provenance:null}, {source:[]}]) {
    const event = JSON.stringify({...full, ...changes});
    await d.run(`rememberReading(${event})`);
    await d.run(`germHandoff("prompt", ${event})`);
    await d.run(`addHumanListening(${event})`);
  }
  d.run(`renderPrivateReading(${JSON.stringify(full)})`);
  assert.equal(d.state.lastEvent.retention_allowed, false);
  await d.run("rememberReading(state.lastEvent)");
  assert.equal(d.calls.filter(c => c.method === "POST").length, 0);
});

test("phone sends only explicit one-shot capture, location and storage choices and honors refusal", async () => {
  const elements = {}, window = new Element(), document = new Element(), calls = [];
  window.location = new URL("https://owner.invalid/remote");
  document.getElementById = id => elements[id] ??= new Element();
  document.createElement = () => new Element();
  const fetch = async (url, opts) => {
    if (url === "/owner/identity") return reply({contract:"centaur/owner-identity/v1", owner:"oida",
      mode:"workspace", workspace_id:"w", generation:"g", binding:"a".repeat(64)});
    if (url === "listening/options") return reply(options);
    assert.equal(url, "remote/listen");
    calls.push(opts);
    return reply(calls.length === 1
      ? {outcome:"refused", listening_event:null, route_outcome:{decisions:[{reason:"Refused"}]}}
      : {outcome:"listened", listening_event:{aggregate:{title:"Test"}}, retention_allowed:false});
  };
  const navigator = {geolocation:{getCurrentPosition(success) { success({coords:{latitude:1, longitude:2}}); }}};
  const context = vm.createContext({window, document, fetch, navigator, URL, Headers, FormData, Blob, AbortController, Option:Element});
  vm.runInContext(ownerSource, context);
  vm.runInContext(readFileSync(new URL("../oida/static/remote.js", import.meta.url), "utf8"), context);
  // Bypass hardware only. Run the real click handler, form builder, dispatch and response paths.
  vm.runInContext('captureFuture = selection => sendCapture(new Float32Array(10), 8000, {selection})', context);
  await flush();
  await elements.listen.fire("click");
  assert.equal(calls.length, 0);
  elements["capture-consent"].checked = true;
  elements["use-location"].checked = true;
  elements.remember.checked = true;
  await elements.listen.fire("click");
  assert.equal(calls[0].headers.get("X-Khipu-Workspace"), "w");
  assert.equal(calls[0].body.get("consent_granted"), "true");
  assert.equal(calls[0].body.get("lat"), "1");
  assert.equal(calls[0].body.get("remember"), "true");
  assert.match(elements.status.textContent, /Refused/);
  await elements.listen.fire("click");
  assert.equal(calls.length, 1);
  elements["capture-consent"].checked = true;
  await elements.listen.fire("click");
  assert.equal(calls[1].body.get("lat"), null);
  assert.equal(calls[1].body.get("remember"), "false");
  assert.match(elements.status.textContent, /withheld/);
  assert.equal(vm.runInContext('state.history.length', context), 0);
});

const agentTarget = {harness:"codex", model_id:"gpt-6.3-astra", deployment_id:"a".repeat(64), effort:"high"};
const qualified = {status:"ready", allow_external_audio:true, models:[
  {...agentTarget, qualified:false, effort:"low"}, {...agentTarget, qualified:true, private_setting:"omitted"},
]};
function wavFixture(seconds = 1, channels = 1, rate = 16000, bits = 16) {
  const frame = channels * bits / 8, size = seconds * rate * frame;
  const data = Buffer.alloc(44 + size);
  data.write("RIFF"); data.writeUInt32LE(size + 36, 4); data.write("WAVEfmt ", 8);
  data.writeUInt32LE(16, 16); data.writeUInt16LE(1, 20); data.writeUInt16LE(channels, 22);
  data.writeUInt32LE(rate, 24); data.writeUInt32LE(rate * frame, 28);
  data.writeUInt16LE(frame, 32); data.writeUInt16LE(bits, 34); data.write("data", 36);
  data.writeUInt32LE(size, 40);
  return data;
}

async function setupAgent(submit, info = qualified, cancel) {
  const d = dashboard({hash:"#settings-listening", agent:(url, opts) => {
    if (url === "/agent-listening/status") return reply(info);
    if (url.startsWith("/operations/")) return cancel(url,opts);
    assert.equal(url, "/agent-listening/listen");
    return submit(JSON.parse(opts.body));
  }});
  await flush();
  assert.equal(d.calls.filter(c => c.url.includes("agent-listening")).length, 0);
  await d.elements.agentCheck.fire("click");
  return d;
}

async function chooseWav(e, data = wavFixture()) {
  e.agentTarget.value = "0";
  await e.agentTarget.fire("change");
  e.agentFile.files = [data instanceof Buffer ? new Blob([data]) : data];
  await e.agentFile.fire("change");
  for (const key of ["agentConsent", "agentAudio", "agentSpeech"]) {
    assert.equal(e.agentSend.disabled, true);
    e[key].checked = true;
    await e[key].fire("change");
  }
}
function agentReply(body) {
  return {status:"completed", retention_allowed:false, receipt:{operation:body.operation_id, requested:body.target,
    contract:"oida/agent-listening/v1", status:"completed", submitted:true,
    effective_model:body.target.model_id, delivery:"accepted", effort:body.target.effort},
    report:{features:[{claim:{statement:"<b>Three pulses</b>"}}], limitations:["Unknown location."]}};
}

test("external listening requires an explicit offline check, owner permission and a qualified target", async () => {
  for (const info of [{...qualified, status:"disabled"}, {...qualified, allow_external_audio:false},
    {...qualified, models:[{...agentTarget, qualified:"true"}]}]) {
    const d = await setupAgent(assert.fail, info);
    assert.equal(d.elements.agentChoices.hidden, true);
    await d.elements.agentSend.fire("click");
    assert.equal(d.calls.filter(c => c.method === "POST").length, 0);
  }
});

test("external listening scopes audio, speech, question and saved identity to one exact target and WAV", async () => {
  const bodies = [];
  const d = await setupAgent(body => { bodies.push(body); return reply(agentReply(body)); });
  const e = d.elements;
  assert.equal(e.agentTarget.options.length, 2);
  await chooseWav(e);
  assert.equal(e.agentSend.disabled, false);
  await e.agentSend.fire("click");
  const body = bodies[0];
  assert.deepEqual(body.target, agentTarget);
  assert.deepEqual(body, {operation_id:body.operation_id, wav_base64:wavFixture().toString("base64"), target:agentTarget,
    consent_granted:true, allow_external_audio:true, allow_speech:true, allow_external_text:false, include_identity:false});
  assert.match(body.operation_id, /^[a-f0-9-]{36}$/);
  assert.equal(d.calls.find(c => c.method === "POST").headers.get("X-Khipu-Workspace"), "fixture");
  assert.match(e.agentReport.textContent, /<b>Three pulses<\/b>/);
  assert.match(e.agentReport.textContent, /Unknown location/);
  assert.equal(d.state.sessions.length, 0);
  assert.equal(d.state.lastEvent, null);
  await e.agentSend.fire("click");
  assert.equal(bodies.length, 1);
  await chooseWav(e, wavFixture(1,2,48000));
  e.agentText.checked = true;
  await e.agentText.fire("change");
  e.agentIdentity.checked = true;
  e.agentFocus.value = "🍃".repeat(1801);
  await e.agentFocus.fire("input");
  assert.equal(e.agentSend.disabled, true);
  e.agentFocus.value = "  What changes?  ";
  await e.agentFocus.fire("input");
  await e.agentSend.fire("click");
  assert.notEqual(bodies[1].operation_id, body.operation_id);
  assert.equal(bodies[1].focus_question, "What changes?");
  assert.equal(bodies[1].include_identity, true);
  assert.equal(bodies[1].allow_external_text, true);
  assert.equal(e.agentFocus.value, "");
  for (const id of ["agentAudio","agentConsent","agentSpeech","agentText","agentIdentity"]) assert.equal(e[id].checked, false);
  await d.window.fire("pagehide");
  assert.equal(e.agentReport.textContent, "");
});

test("external WAV validation and changed files cannot inherit grants or start a provider", async () => {
  const d = await setupAgent(assert.fail);
  const e = d.elements;
  for (const data of [Buffer.from("bad"), wavFixture(61), wavFixture(1,3), wavFixture(1,1,96000),
    wavFixture(1,1,16000,24), {size:12000001, arrayBuffer:assert.fail}]) {
    await chooseWav(e, data);
    await e.agentSend.fire("click");
    assert.match(e.agentStatus.textContent, /Nothing was sent/);
    assert.equal(e.agentConsent.checked, false);
  }
  await chooseWav(e);
  await e.agentFile.fire("change");
  await e.agentSend.fire("click");
  assert.equal(d.calls.filter(c => c.method === "POST").length, 0);
});

test("a submission-only receipt withholds the report", async () => {
  let request;
  const d = await setupAgent(body => {
    request = body;
    return reply({status:"completed", receipt:{submitted:true},
      report:{features:[{claim:{statement:"Tone."}}], limitations:["Uncertain."]}});
  });
  const e = d.elements;
  await chooseWav(e, wavFixture(60, 1, 8000));
  e.agentText.checked = true;
  await e.agentText.fire("change");
  e.agentFocus.value = "Do not send";
  e.agentIdentity.checked = true;
  e.agentText.checked = false;
  await e.agentText.fire("change");
  await e.agentSend.fire("click");
  assert.equal(request.allow_external_text, false);
  assert.equal(request.include_identity, false);
  assert.equal(request.focus_question, undefined);
  assert.match(e.agentStatus.textContent, /target unconfirmed/);
  assert.equal(e.agentReport.hidden, true);
  assert.equal(e.agentReport.textContent, "");
  await e.agentFile.fire("change");
  assert.equal(e.agentReport.hidden, true);
  assert.equal(e.agentReport.textContent, "");
});

test("incomplete versioned receipts and contradictory acknowledgements cannot confirm a reading", async () => {
  for (const change of [{contract:"oida/agent-listening/v1", operation:undefined}, {operation:"other"},
    {requested:{...agentTarget, deployment_id:"b".repeat(64)}}, {effort:"low"}, {submitted:false},
    {delivery:"not_sent"}, {status:"failed"}, {rerouted:true}]) {
    const d = await setupAgent(body => {
      const result = agentReply(body);
      Object.assign(result.receipt, {submitted:true}, change);
      return reply(result);
    });
    await chooseWav(d.elements);
    await d.elements.agentSend.fire("click");
    assert.equal(d.elements.agentReport.hidden, true);
    assert.match(d.elements.agentStatus.textContent, /unconfirmed/);
  }
});

test("external refusals, stale targets and late completions never display a report or trigger a retry", async () => {
  for (const status of ["failed","refused","timeout","cancelled","completed"]) {
    const d = await setupAgent(body => {
      const result = agentReply(body);
      result.status = status;
      result.receipt.effective_model = "other";
      return reply(result);
    });
    await chooseWav(d.elements);
    await d.elements.agentSend.fire("click");
    assert.equal(d.elements.agentReport.hidden, true);
    assert.ok(d.elements.agentStatus.textContent.includes(status === "completed" ? "unconfirmed" : status));
    assert.equal(d.calls.filter(c => c.method === "POST").length, 1);
  }
  let resolveLate, operation;
  const d = await setupAgent(body => new Promise(resolve => {
    operation = body.operation_id;
    resolveLate = () => resolve(reply(agentReply(body)));
  }), qualified, url => {
    assert.equal(url, "/operations/" + operation + "/cancel");
    return reply({cancel_requested:true});
  });
  await chooseWav(d.elements);
  const listen = d.elements.agentSend.fire("click");
  for (let attempt = 0; !resolveLate && attempt < 20; attempt++) await flush();
  assert.ok(resolveLate);
  await d.elements.agentCancel.fire("click");
  resolveLate();
  await listen;
  assert.match(d.elements.agentStatus.textContent, /Cancellation requested/);
  assert.equal(d.elements.agentReport.hidden, true);
  assert.equal(d.calls.filter(c => c.method === "POST").length, 2);
});
