/** Native Pi tools over the existing local Oida owner API. No provider credentials. */
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';

export function localOrigin(value) {
  const url = new URL(value);
  if (url.protocol !== 'http:' || !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname) || !url.port || url.username || url.password || url.search || url.hash || url.pathname !== '/')
    throw new Error('Oida Pi requires an explicit loopback HTTP origin');
  return url.origin;
}

const identifier = /^[A-Za-z0-9_-]{1,80}$/;
const idSchema = {type: 'string', pattern: identifier.source};
const modelSchema = {type: 'string', minLength: 1, maxLength: 256};
const bounded = (value, max) => typeof value === 'string' && value.trim() && Array.from(value).length <= max;

function selection(params) {
  const {audio_model, model_id, listening_mode, focus_question, route_preset = 'basic', response_mode = 'summary'} = params;
  if (!bounded(route_preset, 100) || ['remember', 'recall', 'agent-native'].includes(route_preset) ||
      !['summary', 'full'].includes(response_mode) ||
      (listening_mode !== undefined && !bounded(listening_mode, 100)) ||
      (focus_question !== undefined && (typeof focus_question !== 'string' || Array.from(focus_question).length > 4096)) ||
      (model_id !== undefined && !bounded(model_id, 256)))
    throw new Error('Invalid private listening selection');
  if (audio_model !== undefined && (
    model_id !== undefined || !audio_model || Object.keys(audio_model).length !== 3 ||
    !bounded(audio_model.model_id, 256) || !['oida_moss', 'local_audio'].includes(audio_model.provider_id) ||
    typeof audio_model.deployment_id !== 'string' || !identifier.test(audio_model.deployment_id)))
    throw new Error('Choose one exact local audio selector or a legacy model ID');
  if (params.consent_granted !== undefined && typeof params.consent_granted !== 'boolean')
    throw new Error('Consent must be an explicit boolean');
  return {route_preset, response_mode, audio_model, model_id, listening_mode,
    consent_granted: params.consent_granted === true, focus_question: focus_question?.trim() || undefined};
}

function intendedWorkspace(env, suffix) {
  const values = new Set(['KHIPU', 'TELAR', 'LISTENINGSTACK'].map(prefix =>
    env[`${prefix}_WORKSPACE_${suffix}`]).filter(value => value !== undefined));
  if (values.size > 1) throw new Error('Conflicting Oida workspace configuration');
  return values.values().next().value;
}

export function register(pi, origin, transport = fetch, env = process.env) {
  origin = localOrigin(origin);
  const expected = ['ID', 'GENERATION', 'BINDING'].map(key => intendedWorkspace(env, key));
  let pinned;
  async function request(path, body, signal, headers = {}) {
    const response = await transport(origin + path, {
      method: body === undefined ? 'GET' : 'POST', redirect: 'error',
      headers: {'Content-Type': 'application/json', ...headers},
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(120000)]),
    });
    const reader = response.body.getReader(); let size = 0; const chunks = [];
    try {
      while (true) {
        const {done, value} = await reader.read(); if (done) break;
        size += value.length; if (size > 2 * 1024 * 1024) throw new Error('Oversized Oida response');
        chunks.push(value);
      }
    } finally { await reader.cancel(); }
    const value = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (!response.ok) {
      const error = new Error(`Oida ${response.status}: ${JSON.stringify(value)}`);
      error.status = response.status; error.value = value; throw error;
    }
    return value;
  }
  async function call(path, body, signal) {
    let headers;
    try {
      const owner = await request('/owner/identity', undefined, signal);
      const {workspace_id: id, generation, binding} = owner;
      const workspace = owner.mode === 'workspace' && expected[0] && [id, generation].every(
        value => typeof value === 'string' && /^[!-~]+$/.test(value));
      const standalone = owner.mode === 'legacy' && id == null && generation == null;
      const tuple = [id, generation, binding];
      if (owner.contract !== 'centaur/owner-identity/v1' || owner.owner !== 'oida' ||
          typeof binding !== 'string' || !/^[a-f0-9]{64}$/.test(binding) || !(standalone || workspace) ||
          expected.some((value, i) => value !== undefined && value !== tuple[i]) ||
          (pinned && pinned.some((value, i) => value !== tuple[i])))
        throw new Error('Check the intended Oida owner and KHIPU_WORKSPACE_ID before connecting');
      pinned = tuple;
      if (workspace && body !== undefined) headers = {
        'X-Khipu-Workspace': id, 'X-Khipu-Generation': generation, 'X-Khipu-Binding': binding,
      };
    } catch (error) {
      throw Object.assign(new Error(`Owner verification failed before dispatch. ${error.message}`), {beforeDispatch: true});
    }
    return request(path, body, signal, headers);
  }
  const result = value => ({content: [{type: 'text', text: JSON.stringify(value)}], details: value});
  pi.registerTool({name: 'oida_capabilities', label: 'Oida capabilities',
    description: 'Read owner capabilities. Set include_listening_options for presets, modes and model selectors without inference.',
    parameters: {type: 'object', properties: {include_listening_options: {type: 'boolean'}}, additionalProperties: false},
    async execute(id, params, signal) {
      const capabilities = await call('/gateway/capabilities', undefined, signal);
      if (params.include_listening_options === true) {
        const {route_presets, controls, models} = await call('/listening/options', undefined, signal);
        capabilities.listening_options = {route_presets, controls, models};
      }
      return result(capabilities);
    },
  });
  pi.registerTool({name: 'oida_listen', label: 'Listen with Oida',
    description: 'Listen to an explicitly authorized local file. Incognito, no memory. Choose one discovered local audio_model or model_id. A question applies once. Reuse operation_id only for an exact retry. Respect refusal.',
    parameters: {type: 'object', properties: {
      path: {type: 'string', minLength: 1}, operation_id: {type: 'string', pattern: '^[A-Za-z0-9_-]{1,80}$'},
      permission: {type: 'boolean', const: true},
      consent_granted: {type: 'boolean', description: 'Only when explicit consent covers this specific input.'},
      route_preset: {type: 'string', minLength: 1, maxLength: 100},
      listening_mode: {type: 'string', minLength: 1, maxLength: 100},
      focus_question: {type: 'string', maxLength: 4096},
      response_mode: {type: 'string', enum: ['summary', 'full']},
      audio_model: {type: 'object', properties: {
        provider_id: {type: 'string', enum: ['oida_moss', 'local_audio']},
        model_id: modelSchema, deployment_id: idSchema,
      }, required: ['provider_id', 'model_id', 'deployment_id'], additionalProperties: false},
      model_id: modelSchema,
    }, required: ['path', 'operation_id', 'permission'], additionalProperties: false},
    async execute(id, params, signal) {
      if (params.permission !== true || typeof params.operation_id !== 'string' || !identifier.test(params.operation_id) || typeof params.path !== 'string' || !params.path.trim())
        throw new Error('Explicit permission, local path and operation identity are required');
      if (signal?.aborted) throw new Error('Cancelled before dispatch');
      const operation = 'pi_' + createHash('sha256').update(params.operation_id).digest('hex');
      const options = selection(params);
      try {
        return result(await call('/gateway/listen', {path: params.path, operation_id: operation,
          remember: false, privacy_mode: 'incognito', ephemeral_delivery: true,
          raw_audio_policy: 'not_stored', source_type: 'file', ...options}, signal));
      } catch (error) {
        if (error.beforeDispatch) throw error;
        if (error.status === 409 && error.value?.detail?.receipt)
          return result({status: "existing_operation", receipt: error.value.detail.receipt, report_available: false, note: "Owner refused duplicate dispatch; inspect the receipt. No result replay or payload equivalence is inferred."});
        if (error.status >= 400 && error.status < 500) throw error;
        // A lost response is uncertain execution. Fence commit; never resubmit automatically.
        try { await call(`/operations/${operation}/cancel`, {}, AbortSignal.timeout(5000)); } catch {}
        throw new Error(`Operation ${operation} is unconfirmed; inspect its receipt before retry: ${error.message}`);
      }
    },
  });
  pi.registerTool({name: 'oida_operation', label: 'Oida operation receipt',
    description: 'Inspect or explicitly cancel a prior Pi listening operation. No automatic retry.',
    parameters: {type: 'object', properties: {operation_id: {type: 'string', pattern: '^[A-Za-z0-9_-]{1,80}$'}, cancel: {type: 'boolean'}}, required: ['operation_id'], additionalProperties: false},
    async execute(id, params, signal) {
      if (typeof params.operation_id !== 'string' || !identifier.test(params.operation_id)) throw new Error('Invalid operation identity');
      const operation = 'pi_' + createHash('sha256').update(params.operation_id).digest('hex');
      return result(await call(`/operations/${operation}${params.cancel ? '/cancel' : ''}`, params.cancel ? {} : undefined, signal));
    },
  });
}

export default function (pi) {
  const config = JSON.parse(readFileSync(new URL('./runtime.json', import.meta.url), 'utf8'));
  register(pi, config.origin);
}
