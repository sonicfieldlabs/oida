import test from 'node:test';
import assert from 'node:assert/strict';
import {register, localOrigin} from '../integrations/pi/index.mjs';

const response = (value, status=200) => new Response(JSON.stringify(value), {status});
const origin = 'http://127.0.0.1:8766';
const legacy = {contract:'centaur/owner-identity/v1', owner:'oida', mode:'legacy', binding:'a'.repeat(64)};
const params = {path:'/fixture.wav', operation_id:'one', permission:true};
const selector = {provider_id:'oida_moss', model_id:'instruct', deployment_id:'audio-123'};

function setup(handle = () => response({status:'complete'}), owner = legacy, env = {}) {
  const tools = {}, calls = [], checks = [];
  register({registerTool(tool) { tools[tool.name] = tool; }}, origin, async (url, opts) => {
    assert.equal(opts.redirect, 'error');
    if (url === origin + '/owner/identity') {
      checks.push(opts);
      assert.equal(opts.method, 'GET');
      assert.equal(opts.headers['X-Khipu-Binding'], undefined);
      return response(owner);
    }
    calls.push([url, opts]);
    return handle(url, opts);
  }, env);
  return {tools, calls, checks};
}

test('Pi tools bind fixed owner routes and stable identity without retaining memory', async () => {
  const {tools, calls} = setup();
  assert.deepEqual(Object.keys(tools), ['oida_capabilities','oida_listen','oida_operation']);
  await tools.oida_listen.execute('host1', params);
  await tools.oida_listen.execute('host2', params);
  const body = JSON.parse(calls[0][1].body);
  assert.equal(body.operation_id, JSON.parse(calls[1][1].body).operation_id);
  assert.equal(body.remember, false);
  assert.equal(body.ephemeral_delivery, true);
  assert.equal(body.privacy_mode, 'incognito');
  assert.equal(body.raw_audio_policy, 'not_stored');
  assert.equal(body.response_mode, 'summary');
  assert.equal(body.focus_question, undefined);
  assert.equal(calls[0][1].headers['X-Khipu-Binding'], undefined);
  await assert.rejects(tools.oida_listen.execute('x', {...params, permission:false}));
  await tools.oida_operation.execute('x', {operation_id:'one', cancel:true});
  assert.match(calls.at(-1)[0], /\/operations\/pi_[a-f0-9]{64}\/cancel$/);
});

test('Pi discovers and passes exact local listening selections once without inferring grants', async () => {
  const options = {models:[{audio_model:selector}], route_presets:[{id:'basic'}], controls:{selectable_modes:['mode-a']}};
  const {tools, calls} = setup(url => response(url.endsWith('/listening/options') ? options : {}));
  const capabilities = await tools.oida_capabilities.execute('x', {include_listening_options:true});
  assert.deepEqual(capabilities.details.listening_options, options);
  await tools.oida_listen.execute('x', {...params, audio_model:selector, listening_mode:'mode-a',
    focus_question:' focus ', response_mode:'full', consent_granted:true, remember:true, allow_external_audio:true});
  const body = JSON.parse(calls.at(-1)[1].body);
  assert.deepEqual(body.audio_model, selector);
  assert.equal(body.listening_mode, 'mode-a');
  assert.equal(body.focus_question, 'focus');
  assert.equal(body.response_mode, 'full');
  assert.equal(body.consent_granted, true);
  assert.equal(body.remember, false);
  assert.equal(body.allow_external_audio, undefined);
  await tools.oida_listen.execute('x', {...params, operation_id:'two', route_preset:'signal'});
  const next = JSON.parse(calls.at(-1)[1].body);
  assert.equal(next.route_preset, 'signal');
  assert.equal(next.audio_model, undefined);
  assert.equal(next.focus_question, undefined);
  assert.equal(next.consent_granted, false);
});

test('Pi rejects malformed or unsupported inputs without dispatching or cancelling', async () => {
  const {tools, calls, checks} = setup();
  for (const fields of [
    {audio_model:selector, model_id:'other'}, {audio_model:{...selector, token:'test'}},
    {audio_model:{...selector, provider_id:'external'}}, {operation_id:undefined},
    {route_preset:'remember'}, {response_mode:'other'}, {focus_question:'🍃'.repeat(4097)}, {consent_granted:'true'},
  ]) await assert.rejects(tools.oida_listen.execute('x', {...params, ...fields}));
  assert.equal(calls.length + checks.length, 0);
});

test('Pi pairs workspace mutations and rejects a restart on a different binding before dispatch', async () => {
  const owner = {...legacy, mode:'workspace', workspace_id:'w', generation:'g'};
  for (const env of [{}, {KHIPU_WORKSPACE_ID:'wrong'}, {KHIPU_WORKSPACE_ID:'w', KHIPU_WORKSPACE_GENERATION:'old'}]) {
    const {tools, calls} = setup(undefined, owner, env);
    await assert.rejects(tools.oida_listen.execute('x', params), /before dispatch/);
    assert.equal(calls.length, 0);
  }
  const {tools, calls} = setup(undefined, owner, {KHIPU_WORKSPACE_ID:'w'});
  await tools.oida_listen.execute('x', params);
  const headers = calls[0][1].headers;
  assert.equal(headers['X-Khipu-Workspace'], 'w');
  assert.equal(headers['X-Khipu-Generation'], 'g');
  assert.equal(headers['X-Khipu-Binding'], owner.binding);
  owner.binding = 'b'.repeat(64);
  await assert.rejects(tools.oida_operation.execute('x', {operation_id:'one', cancel:true}), /before dispatch/);
  assert.equal(calls.length, 1);
});

test('Pi cancellation and failure fence owner commit without replay', async () => {
  const {tools, calls} = setup(url => {
    if (url.endsWith('/cancel')) return response({status:'cancelled'});
    throw new Error('connection lost');
  });
  await assert.rejects(tools.oida_listen.execute('x', params), /unconfirmed/);
  assert.equal(calls.length, 2);
  assert.match(calls[1][0], /cancel$/);
  const c = new AbortController();
  c.abort();
  await assert.rejects(tools.oida_listen.execute('x', params, c.signal), /before dispatch/);
  assert.equal(calls.length, 2);
});

test('Pi refuses remote origins, redirects and oversized responses', async () => {
  for (const url of ['https://127.0.0.1:8766','http://remote.example:8766','http://user@localhost:8766','http://localhost:8766/private'])
    assert.throws(() => localOrigin(url));
  const {tools} = setup(() => new Response('x'.repeat(2*1024*1024+1)));
  await assert.rejects(tools.oida_capabilities.execute('x', {}), /Oversized/);
});

test('Owner duplicate refusal returns a receipt without replay or cancellation', async () => {
  const {tools, calls} = setup(() => response({detail:{receipt:{id:'existing',status:'complete'}}},409));
  const result = await tools.oida_listen.execute('x', params);
  assert.equal(result.details.status, 'existing_operation');
  assert.equal(result.details.report_available, false);
  assert.equal(calls.length, 1);
});

test('Refused and withheld listens never trigger retries or cancellation', async () => {
  const refusal = {outcome:'refused', listening_event:null, route_outcome:{receipt:{recovery:'stop'}}};
  for (const status of [200, 423]) {
    const {tools, calls} = setup(() => response(refusal, status));
    const promise = tools.oida_listen.execute('x', params);
    if (status === 200) assert.deepEqual((await promise).details, refusal);
    else await assert.rejects(promise, /423/);
    assert.equal(calls.length, 1);
  }
});
