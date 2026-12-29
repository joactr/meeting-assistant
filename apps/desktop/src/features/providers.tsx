import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { Eye, EyeOff } from 'lucide-react';
import { useNavigate } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { ApplicationError, nativeAvailable, nativeRequest, request } from '../lib/bridge';
import { useNativeResource, useResource } from '../lib/queries';
import { updatePreferences } from '../lib/preferences';
import { array, humanize, id, item, items, label, number, object, revision, text, type Json, type RecordData } from '../lib/data';
import { AsyncView, Badge, buttonClass, CommandButton, CommandForm, ConfirmCommand, Details, Empty, ErrorNotice, FieldInput, Grid, Modal, Notice, Panel, Toolbar, type Field } from '../components/ui';
import { FilterDisclosure } from '../components/controls';
import { LANGUAGES } from './library';
import { useInterface } from '../lib/ui-store';
import styles from './workspace.module.css';

/** Settings tab labels in order; the tab set persists its selection under their joined key. */
export const settingsTabs = ['Transcription & AI', 'Audio', 'Meetings', 'Integrations', 'Privacy & data', 'App'];

/** Opens Settings on the Transcription & AI tab. */
export function SetupLink({ children = 'Open Settings' }: { children?: ReactNode }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const open = useMutation({ mutationFn: async () => {
    if (nativeAvailable()) await updatePreferences({ selected_tabs: { [settingsTabs.join('|')]: 'Transcription & AI' } });
    await client.invalidateQueries({ queryKey: ['native'] });
    await navigate({ to: '/settings' });
  } });
  return <button type="button" disabled={open.isPending} onClick={() => open.mutate()}>{children}</button>;
}

/** Opens the Get started dialog, where a transcription model is chosen and downloaded; `onClick` first closes the caller's dialog. */
export function GetStartedLink({ children = 'Set up transcription', onClick }: { children?: ReactNode; onClick?: () => void }) {
  const setOpen = useInterface((state) => state.setGetStartedOpen);
  return <button type="button" onClick={() => { onClick?.(); setOpen(true); }}>{children}</button>;
}

const taskLabels: Record<string, string> = { asr: 'Transcription', diarization: 'Speakers', cues: 'Live suggestions', summary: 'Summary', actions: 'Actions', topics: 'Topics', artifacts: 'Artifacts', minutes: 'Minutes', briefings: 'Briefings', ask: 'Ask', digest: 'Digest', embeddings: 'Search by meaning', general: 'All AI tasks' };
const taskLabel = (task: string): string => taskLabels[task] ?? task;

const profileName = (profile: RecordData): string => text(profile.name) || text(profile.model_id) || label(profile);
const connectionName = (profile: RecordData, connections: RecordData[]): string => { const connection = connections.find((candidate) => id(candidate) === profile.connection_id); return connection ? PROVIDERS[text(connection.adapter_id)] ?? label(connection) : ''; };
const profileLabel = (profile: RecordData, connections: RecordData[]): string => { const connection = connectionName(profile, connections); return connection ? `${profileName(profile)} (${connection})` : profileName(profile); };

export function SecureSecret({ label: promptLabel, onStored, action = 'Save credential…' }: { label: string; onStored: (reference: string) => void; action?: string }) {
  const command = useMutation({ mutationFn: () => nativeRequest('vault_prompt', { secretRef: `credential:${crypto.randomUUID()}`, label: promptLabel }), onSuccess: (result) => { if (result.stored === true) onStored(text(result.secret_ref)); } });
  return <div><button type="button" disabled={!nativeAvailable() || command.isPending} onClick={() => command.mutate()}>{command.isPending ? 'Waiting…' : action}</button>{Boolean(command.error) && <ErrorNotice error={command.error} />}</div>;
}

/** API key field: hidden text with a show toggle; stored by the engine on blur. `saved` = a key is already stored; leaving it empty keeps it. `onInput` sees the text as typed. */
export function SecretInput({ label: fieldLabel, onStored, onInput, saved = false }: { label: string; onStored: (reference: string, value: string) => void; onInput?: (value: string) => void; saved?: boolean }) {
  const [value, setValue] = useState('');
  const [shown, setShown] = useState(false);
  const inputId = useId();
  const store = useMutation({ mutationFn: (secret: string) => request('secrets.store', { value: secret }), onSuccess: (result, secret) => onStored(text(result.secret_ref), secret) });
  return <div><label htmlFor={inputId}>{fieldLabel}</label><span className={styles.secret}><input id={inputId} type={shown ? 'text' : 'password'} autoComplete="off" spellCheck={false} placeholder={saved ? 'API key saved' : undefined} value={value} onChange={(event) => { setValue(event.target.value); onInput?.(event.target.value); }} onBlur={() => { if (value.trim()) store.mutate(value); }} /><button type="button" aria-label={`${shown ? 'Hide' : 'Show'} ${fieldLabel}`} onClick={() => setShown(!shown)}>{shown ? <EyeOff size={16} /> : <Eye size={16} />}</button></span>{Boolean(store.error) && <ErrorNotice error={store.error} />}</div>;
}

/** Which model each AI task uses. Models come from the summaries setup; each one saved there is a choice here. */
export function TaskRoutingSettings() {
  const connections = useResource('entity.list', { collection: 'provider_connections' });
  const profiles = useResource('entity.list', { collection: 'model_profiles' });
  const policies = useResource('entity.list', { collection: 'task_policies' });
  const used = new Set(items(policies.data).flatMap((row) => [text(row.model_profile_id), ...(Array.isArray(row.fallback_ids) ? row.fallback_ids : []).map((value) => text(value))]));
  const unused = items(profiles.data).filter((profile) => !used.has(id(profile)));
  return <Panel title="Task routing" actions={<TaskRouting profiles={items(profiles.data)} connections={items(connections.data)} />}><AsyncView query={policies}>{(data) => <>
    {items(data).length === 0 ? <Empty title="No task routing" /> : items(data).map((row) => { const assigned = items(profiles.data).find((profile) => id(profile) === text(row.model_profile_id)); return <article key={id(row)} className={styles.actionRow}><div><strong>{taskLabel(text(row.task))}</strong><p>{assigned ? profileLabel(assigned, items(connections.data)) : 'Model not found'}</p></div><TaskRouting row={row} profiles={items(profiles.data)} connections={items(connections.data)} /></article>; })}
    {unused.map((profile) => <article key={id(profile)} className={styles.actionRow}><div><strong>{profileLabel(profile, items(connections.data))}</strong><p>Not used by any task</p></div><ConfirmCommand trigger="Remove" title={`Remove ${profileName(profile)}?`} message="It stops appearing as a choice. Saved API keys stay in the vault." operation="entity.delete" payload={{ collection: 'model_profiles', id: id(profile), expected_revision: revision(profile) }} /></article>)}
  </>}</AsyncView></Panel>;
}

function taskPolicyFields(profiles: RecordData[], connections: RecordData[], row?: RecordData): Field[] {
  const current = (name: string, fallback: Json): Json => row?.[name] ?? fallback;
  const saved = text(row?.language);
  const languages = [{ value: '', label: 'Same as the meeting' }, ...LANGUAGES.map(([value, name]) => ({ value: value as string, label: name as string }))];
  // 'auto' is the old spelling of "same as the meeting".
  const language = saved === 'auto' ? '' : saved;
  return [
    { name: 'task', label: 'Task', type: 'select', value: current('task', 'summary'), options: Object.keys(taskLabels).map((value) => ({ value, label: taskLabel(value) })) },
    { name: 'model_profile_id', label: 'Model', type: 'select', required: true, value: current('model_profile_id', ''), options: [{ value: '', label: 'Choose a model' }, ...profiles.map((profile) => ({ value: id(profile), label: profileLabel(profile, connections) }))] },
    { name: 'language', label: 'Output language', type: 'select', value: language, options: language && !languages.some((option) => option.value === language) ? [...languages, { value: language, label: language }] : languages, advanced: true },
    { name: 'deadline_ms', label: 'Deadline (seconds)', type: 'number', value: number(row?.deadline_ms, 60000) / 1000, min: 1, max: 1800, advanced: true },
    { name: 'token_limit', label: 'Maximum output tokens', type: 'number', value: current('token_limit', 4096), min: 1, max: 32768, advanced: true },
    { name: 'budget_limit', label: 'Max cost per task (0 = no cap)', type: 'number', value: current('budget_limit', 0), min: 0, advanced: true },
  ];
}

/** Add or edit a task route. Fallbacks are ticked in order and sent as the same id array; the deadline is shown in seconds and sent in milliseconds. */
function TaskRouting({ row, profiles, connections }: { row?: RecordData; profiles: RecordData[]; connections: RecordData[] }) {
  const [fallbacks, setFallbacks] = useState<string[]>(() => (Array.isArray(row?.fallback_ids) ? row.fallback_ids : []).map((value) => text(value)));
  const others = profiles.filter((profile) => id(profile) !== text(row?.model_profile_id));
  const title = row ? 'Edit task routing' : 'Add task routing';
  const rev = useRef(row?.revision ?? 1);
  return <Modal onOpenChange={(open) => { if (open) rev.current = row?.revision ?? 1; }} trigger={<button>{title}</button>} title={title}>
    <CommandForm operation={row ? 'entity.update' : 'entity.create'} fixed={{ collection: 'task_policies', ...(row ? { id: row.id ?? '', expected_revision: rev.current } : {}) }} fields={taskPolicyFields(profiles, connections, row)} mapPayload={(payload) => ({ ...payload, deadline_ms: typeof payload.deadline_ms === 'number' ? Math.round(payload.deadline_ms * 1000) : payload.deadline_ms ?? null, fallback_ids: fallbacks.filter((fallback) => fallback !== payload.model_profile_id) })}>
      {others.length > 0 && <fieldset><legend>Fallback models (tried in the order ticked)</legend>{others.map((profile) => <label key={id(profile)} className={styles.check}><input type="checkbox" checked={fallbacks.includes(id(profile))} onChange={(event) => setFallbacks(event.target.checked ? [...fallbacks, id(profile)] : fallbacks.filter((fallback) => fallback !== id(profile)))} />{profileLabel(profile, connections)}</label>)}</fieldset>}
    </CommandForm>
  </Modal>;
}

const FIXED_HOSTS: Record<string, string> = { openai: 'api.openai.com', openrouter: 'openrouter.ai', anthropic: 'api.anthropic.com', gemini: 'generativelanguage.googleapis.com' };

/** True when an Ollama model name routes to Ollama's remote cloud service. */
export function isOllamaCloudModel(model: string): boolean {
  const lower = model.trim().toLowerCase();
  return lower === 'cloud' || lower.endsWith(':cloud') || lower.endsWith('-cloud') || lower.endsWith('cloud');
}

/** Host that would receive meeting data, or '' when the endpoint is this device and needs no consent. */
export function consentHost(adapter: string, endpoint: string, model = ''): string {
  if (adapter === 'ollama') return isOllamaCloudModel(model) ? 'Ollama cloud' : '';
  const fixed = FIXED_HOSTS[adapter];
  if (fixed) return fixed;
  const value = endpoint.trim();
  let host = '';
  try { host = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `http://${value}`).hostname; } catch { /* still typing */ }
  return host === 'localhost' || host === '[::1]' || /^127(\.\d{1,3}){3}$/.test(host) ? '' : host || 'this provider';
}

/** True when an endpoint parses as a complete http(s) URL with a host and no userinfo, query, or fragment. */
export function isValidModelsEndpoint(endpoint: string): boolean {
  const value = endpoint.trim();
  if (!/^https?:\/\//i.test(value)) return false;
  let parsed: URL;
  try { parsed = new URL(value); } catch { return false; }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
  if (!parsed.hostname) return false;
  if (parsed.username || parsed.password) return false;
  if (parsed.search || value.includes('?')) return false;
  if (parsed.hash || value.includes('#')) return false;
  return true;
}
/** AI providers by display name, in the order the picker lists them. */
export const PROVIDERS: Record<string, string> = { openrouter: 'OpenRouter', openai: 'OpenAI', anthropic: 'Anthropic', gemini: 'Google Gemini', ollama: 'Ollama', 'azure-openai': 'Azure OpenAI', 'openai-compatible': 'Other OpenAI-compatible service' };
const providerOrder = Object.keys(PROVIDERS);

/** One form that creates the connection, profile, consent and task policies for summaries. */
export function LlmSetup() {
  const descriptors = items(useResource('providers.descriptors').data);
  const status = useResource('setup.status');
  const client = useQueryClient();
  const running = object(status.data?.ollama).available === true;
  const rank = (adapter: string): number => adapter === 'ollama' && running ? -1 : providerOrder.indexOf(adapter) + 1 || 99;
  const adapters = descriptors.filter((descriptor) => Array.isArray(descriptor.roles) && descriptor.roles.includes('llm')).map(id).sort((a, b) => rank(a) - rank(b));
  const connections = items(useResource('entity.list', { collection: 'provider_connections' }).data);
  const profiles = items(useResource('entity.list', { collection: 'model_profiles' }).data);
  const consents = items(useResource('consents.list').data);
  const active = object(status.data?.llm);
  const activeProfile = profiles.find((profile) => id(profile) === text(active.profile_id));
  const activeConnection = connections.find((connection) => id(connection) === activeProfile?.connection_id);
  const [choice, setChoice] = useState('');
  const [model, setModel] = useState<string | null>(null);
  const [endpoint, setEndpoint] = useState<string | null>(null);
  const [keyText, setKeyText] = useState('');
  const [stored, setStored] = useState({ value: '', ref: '' });
  const [keyVersion, setKeyVersion] = useState(0);
  const [contextWindow, setContextWindow] = useState<string | null>(null);
  const [agreed, setAgreed] = useState(false);
  const [fetchedModels, setFetchedModels] = useState<{ adapter: string; endpoint: string; items: RecordData[] } | null>(null);
  const formGeneration = useRef(0);
  const adapter = choice || text(active.adapter) || adapters[0] || 'ollama';
  const onActive = adapter === text(active.adapter);
  const typedModel = model ?? (onActive ? text(active.model_id) : '');
  const endpointValue = endpoint ?? (onActive ? text(activeConnection?.endpoint) : '');
  const isOllama = adapter === 'ollama';
  const needsEndpoint = adapter === 'openai-compatible' || adapter === 'azure-openai';
  const sameDestination = onActive && (!needsEndpoint || endpointValue === text(activeConnection?.endpoint));
  // The saved key is a vault reference; reuse it only for the same provider and endpoint so it never goes to another host.
  const savedRef = sameDestination && !isOllama ? text(activeConnection?.secret_ref) : '';
  // A typed key counts once the vault holds that exact text: stored on blur, or by Save when Save comes first.
  const keyRef = keyText ? (stored.value === keyText ? stored.ref : '') : savedRef;
  const endpointValid = !needsEndpoint || isValidModelsEndpoint(endpointValue);
  const ollamaListed = useResource('setup.models', { adapter }, adapters.length > 0 && isOllama);
  // The engine lists Ollama's chat models largest first; the first is the default.
  const ollamaModels = isOllama ? items(ollamaListed.data).map(id).filter(Boolean) : [];
  const modelValue = typedModel || ollamaModels[0] || '';
  const destination = consentHost(adapter, endpointValue, modelValue);
  const listModels = useMutation({
    mutationFn: async (submitted: { generation: number; adapter: string; endpoint: string; needsEndpoint: boolean; keyText: string; keyRef: string; acceptedDestination: boolean }) => {
      const secret = submitted.keyText && !submitted.keyRef ? text((await request('secrets.store', { value: submitted.keyText })).secret_ref) : submitted.keyRef;
      if (submitted.keyText && secret && stored.value !== submitted.keyText) setStored({ value: submitted.keyText, ref: secret });
      const result = await request('setup.models', {
        adapter: submitted.adapter,
        ...(submitted.needsEndpoint ? { endpoint: submitted.endpoint } : {}),
        ...(secret ? { secret_ref: secret } : {}),
        ...(submitted.acceptedDestination ? { accepted_destination: true } : {}),
      });
      return { adapter: submitted.adapter, endpoint: submitted.endpoint, items: items(result) };
    },
    onSuccess: (result, submitted) => {
      if (formGeneration.current === submitted.generation) setFetchedModels(result);
    },
  });
  const save = useMutation({
    mutationFn: async (submitted: { generation: number; adapter: string; model: string; endpoint: string; needsEndpoint: boolean; isOllama: boolean; keyText: string; keyRef: string; windowValue: string; destination: string; agreed: boolean }) => {
      const secret = submitted.keyText && !submitted.keyRef ? text((await request('secrets.store', { value: submitted.keyText })).secret_ref) : submitted.keyRef;
      return request('setup.llm', { adapter: submitted.adapter, model: submitted.model, ...(submitted.needsEndpoint ? { endpoint: submitted.endpoint } : {}), ...(!submitted.isOllama && secret ? { secret_ref: secret } : {}), ...(submitted.windowValue ? { context_window: Number(submitted.windowValue) } : {}), ...(submitted.destination ? { accepted_destination: submitted.agreed } : {}) });
    },
    // Clear the typed key only if the user has not edited the key or switched providers since saving started.
    onSuccess: async (_result, submitted) => {
      if (formGeneration.current === submitted.generation) {
        setKeyText('');
        setKeyVersion((version) => version + 1);
      }
      await client.invalidateQueries({ queryKey: ['engine'] });
    },
  });
  // Test checks what is saved, so it waits until the form matches it.
  const dirty = (choice !== '' && !onActive) || (model !== null && model !== text(active.model_id)) || keyText !== '' || (endpoint !== null && endpoint !== text(activeConnection?.endpoint));
  const test = useMutation({ mutationFn: () => request('providers.test', { connection_id: id(activeConnection ?? {}), profile_id: text(active.profile_id), ...(destination ? { accepted_destination: true } : {}) }) });
  // Already allowed for this destination: no checkbox, unless the engine still asks (other data or scope).
  const consented = sameDestination && activeConnection !== undefined && consents.some((row) => text(row.destination_fingerprint) === destinationOf(activeConnection) && !row.revoked_at);
  const consentError = (save.error instanceof ApplicationError && save.error.code === 'consent_required') || (listModels.error instanceof ApplicationError && listModels.error.code === 'consent_required');
  const askConsent = Boolean(destination) && (!consented || consentError);
  const modelsConsented = !destination || (consented && !consentError) || agreed;
  const canRequestModels = !isOllama && Boolean((keyRef || keyText.trim()) && (adapter === 'openrouter' || adapter === 'openai' || (adapter === 'openai-compatible' && endpointValid)));
  const matchingModels = !isOllama && fetchedModels && fetchedModels.adapter === adapter && (!needsEndpoint || fetchedModels.endpoint === endpointValue.trim()) ? fetchedModels.items : [];
  const available = isOllama ? items(ollamaListed.data) : matchingModels;
  const picked = available.find((row) => id(row) === modelValue)?.context_length;
  const savedWindow = onActive && model === null && typeof activeProfile?.context_window === 'number' ? String(activeProfile.context_window) : undefined;
  const windowValue = contextWindow ?? savedWindow ?? (typeof picked === 'number' ? String(picked) : isOllama ? '' : '128000');
  const missingKey = !isOllama && adapter !== 'openai-compatible' && !keyText && !savedRef;
  const choose = (value: string): void => { formGeneration.current += 1; setChoice(value); setModel(''); setEndpoint(''); setKeyText(''); setContextWindow(null); setAgreed(false); setFetchedModels(null); save.reset(); test.reset(); listModels.reset(); };
  const updateKey = (value: string): void => { formGeneration.current += 1; setKeyText(value); };
  const listModelsDisabledReason = needsEndpoint && !endpointValid
    ? 'Use a full http:// or https:// URL'
    : !(keyRef || keyText.trim())
      ? 'Enter an API key'
      : !modelsConsented && destination
        ? 'Allow contacting this provider'
        : undefined;
  if (adapters.length === 0) return null;
  // stopPropagation: the dialog can open from inside another form (Search), and React bubbles submit through portals.
  return <form className={styles.settingsForm} onSubmit={(event) => { event.preventDefault(); event.stopPropagation(); save.mutate({ generation: formGeneration.current, adapter, model: modelValue, endpoint: endpointValue, needsEndpoint, isOllama, keyText, keyRef, windowValue, destination, agreed }); }}>
    <FieldInput field={{ name: 'provider', label: 'Provider', type: 'select', options: adapters.map((value) => ({ value, label: value === 'ollama' && running ? 'Ollama (running on this computer)' : PROVIDERS[value] ?? value })) }} value={adapter} onChange={(value) => choose(text(value))} />
    {needsEndpoint && <FieldInput field={{ name: 'endpoint', label: 'Endpoint', required: true }} value={endpointValue} onChange={(value) => { formGeneration.current += 1; setEndpoint(text(value)); setAgreed(false); setFetchedModels(null); listModels.reset(); }} />}
    {!isOllama && <SecretInput key={`${adapter}:${keyVersion}`} label="API key" saved={Boolean(savedRef) && !keyText} onInput={updateKey} onStored={(ref, value) => setStored({ ref, value })} />}
    {ollamaModels.length > 0
      ? <FieldInput field={{ name: 'model', label: 'Model', type: 'select', required: true, options: [...(ollamaModels.includes(modelValue) ? [] : [modelValue]), ...ollamaModels].map((name) => ({ value: name, label: name })) }} value={modelValue} onChange={(value) => setModel(text(value))} />
      : <FieldInput field={{ name: 'model', label: 'Model', required: true, ...(available.length > 0 ? { suggestions: available.map(id) } : {}) }} value={modelValue} onChange={(value) => { const next = text(value); setModel(next); if (consentHost(adapter, endpointValue, next) !== destination) setAgreed(false); }} />}
    {askConsent && <label className={styles.check}><input type="checkbox" checked={agreed} onChange={(event) => setAgreed(event.target.checked)} />Send meeting data to {destination}</label>}
    {!isOllama && (adapter === 'openrouter' || adapter === 'openai' || adapter === 'openai-compatible') && <Toolbar>
      <button type="button" title={listModelsDisabledReason} disabled={!nativeAvailable() || !canRequestModels || !modelsConsented || listModels.isPending} onClick={() => listModels.mutate({ generation: formGeneration.current, adapter, endpoint: endpointValue.trim(), needsEndpoint, keyText, keyRef, acceptedDestination: Boolean(destination) && (agreed || (consented && !consentError)) })}>{listModels.isPending ? 'Loading models…' : 'List models'}</button>
      {listModelsDisabledReason && <small>{listModelsDisabledReason}</small>}
    </Toolbar>}
    {isOllama && ollamaListed.isLoading && <p>Loading models…</p>}
    {(Boolean(listModels.error) || (isOllama && Boolean(ollamaListed.error))) && <ErrorNotice error={listModels.error ?? ollamaListed.error} />}
    <FilterDisclosure title="Advanced"><FieldInput field={{ name: 'context_window', label: 'Context window (tokens)', type: 'number', min: 1 }} value={windowValue} onChange={(value) => setContextWindow(text(value))} /></FilterDisclosure>
    {Boolean(save.error) && <ErrorNotice error={save.error} />}
    {save.isSuccess && <Notice>AI for summaries is set up.</Notice>}
    <Toolbar>
      <button type="submit" disabled={!nativeAvailable() || !modelValue || missingKey || (askConsent && !agreed) || save.isPending}>{save.isPending ? 'Saving…' : 'Save'}</button>
      {status.data?.llm_ready === true && activeConnection && <button type="button" title={dirty ? 'Save your changes first' : `Send a short test request${destination ? ` to ${destination}` : ''}`} disabled={!nativeAvailable() || dirty || test.isPending} onClick={() => test.mutate()}>{test.isPending ? 'Testing…' : 'Test connection'}</button>}
    </Toolbar>
    {!dirty && test.isSuccess && <Notice>Connected.</Notice>}
    {!dirty && Boolean(test.error) && <ErrorNotice error={test.error} />}
  </form>;
}

/** Opens the AI setup in place, so an action that needs it can be fixed where it is. */
export function LlmSetupButton({ children = 'Set up AI…' }: { children?: ReactNode }) {
  return <Modal trigger={<button type="button">{children}</button>} title="AI for summaries"><LlmSetup /></Modal>;
}

/** Shows `children` once summaries have an AI provider, and `fallback` (the setup button) until then. */
export function NeedsLlm({ children, fallback = <LlmSetupButton /> }: { children: ReactNode; fallback?: ReactNode }) {
  const status = useResource('setup.status');
  return status.data?.llm_ready === false ? <>{fallback}</> : <>{children}</>;
}

/** One notice for a whole tab of AI results, instead of a setup button on each panel. */
export function LlmNotice({ children }: { children: ReactNode }) {
  const status = useResource('setup.status');
  return status.data?.llm_ready === false ? <Notice><span>{children}</span><Toolbar><LlmSetupButton /></Toolbar></Notice> : null;
}

/** Where a connection sends data: the canonical destination the engine persists on the row and stores in consents. */
export function destinationOf(connection: RecordData): string {
  return text(connection.destination_fingerprint ?? object(connection.nonsecret_settings).destination_fingerprint ?? connection.endpoint);
}

const downloading = (entry: RecordData): boolean => ['downloading', 'extracting'].includes(text(object(entry.download).state));
const mib = (bytes: number): string => (bytes / 1024 / 1024).toFixed(0);
const formatSize = (bytes: number): string => {
  const megabytes = bytes / 1024 / 1024;
  if (megabytes >= 1024) return `${(megabytes / 1024).toFixed(1)} GiB`;
  return `${Math.round(megabytes)} MiB`;
};
const MODEL_NAMES: Record<string, string> = {
  'whisper-large-v3-turbo': 'Whisper Large v3 Turbo',
  'whisper-large-v3': 'Whisper Large v3',
  'whisper-small-multilingual': 'Whisper Small Multilingual',
  'parakeet-tdt-v3-int8': 'Parakeet v3',
  'cohere-transcribe-2.0': 'Cohere Transcribe 2.0',
  'cohere-transcribe-2.0-nano': 'Cohere Transcribe 2.0 Nano',
  'phonon-2.5': 'Phonon 2.5',
  'peel-listen-1': 'Peel Listen 1',
  'tinyasr-en-es-it-pt': 'TinyASR',
  'community-1': 'Speaker Labels (Community 1)',
  'multilingual-e5-small-onnx': 'Multilingual E5 Small',
};
export const modelDisplayName = (entry: RecordData): string => {
  const explicit = text(entry.title ?? entry.display_name ?? entry.name);
  return explicit || MODEL_NAMES[id(entry)] || label(entry);
};
/** A routed task's model by product name; the engine reports the catalog id. */
export const choiceLabel = (choice: RecordData): string => MODEL_NAMES[text(choice.model_id)] ?? text(choice.label);
/** What each local model is good at; the catalog carries sizes and licenses, not this. */
const MODEL_NOTES: Record<string, string> = {
  'whisper-large-v3-turbo': '99 languages · fast, good accuracy',
  'whisper-large-v3': '99 languages · most accurate Whisper, slower',
  'whisper-small-multilingual': '99 languages · lightest, less accurate',
  'parakeet-tdt-v3-int8': '25 European languages · fast',
  'phonon-2.5': '25 languages · Parakeet retrained by Fermion Research',
  'peel-listen-1': 'English only · very small and fast',
  'tinyasr-en-es-it-pt': 'English, Spanish, Italian, Portuguese · smallest and fastest, less accurate',
  'cohere-transcribe-2.0-nano': '14 languages · small',
  'cohere-transcribe-2.0': '14 languages · large, high accuracy',
  'community-1': 'Tells speakers apart in the transcript',
};
const modelNote = (entry: RecordData): string => {
  const note = MODEL_NOTES[id(entry)];
  return note ? `${note} · ${entry.gpu === true ? 'uses your NVIDIA GPU' : 'runs on the CPU'}` : '';
};
const modelBytes = (entry: RecordData): number => typeof entry.bytes === 'number' ? entry.bytes : array(entry.files).reduce((total, file) => total + number(file.bytes), 0);

// A missing runtime can leave the model files on disk. A shared runtime can also outlive a model.
function downloadPlan(entry: RecordData, catalogItems: RecordData[]) {
  const runtime = catalogItems.find((row) => row.id === entry.runtime_id);
  const modelSize = entry.files_installed ? 0 : modelBytes(entry);
  const runtimeSize = runtime && (!runtime.installed || entry.runtime_outdated) ? modelBytes(runtime) : 0;
  const diskBytes = (modelSize ? number(object(entry.minimum_resources).free_disk_bytes) : 0)
    + (runtimeSize ? number(object(runtime?.minimum_resources).free_disk_bytes) : 0);
  return { runtime, modelSize, runtimeSize, totalSize: modelSize + runtimeSize, diskBytes };
}

const gpuHardwareVerified = (runtime?: RecordData): boolean => {
  if (!runtime) return false;
  const check = object(object(runtime.host_check).gpu);
  return check.met === true && Array.isArray(check.gpus) && check.gpus.length > 0;
};
/** catalog.list, refreshed every second while a download runs and everything else once it ends. */
export function useCatalog() {
  const client = useQueryClient();
  const query = useResource('catalog.list', {}, true, (data) => items(data).some(downloading));
  const busy = items(query.data).some(downloading);
  const wasBusy = useRef(false);
  useEffect(() => {
    if (wasBusy.current && !busy) void client.invalidateQueries({ queryKey: ['engine'] });
    wasBusy.current = busy;
  }, [busy]);
  return query;
}

/** Top-bar progress banner for active model downloads when the setup dialog is closed. */
export function ModelDownloadBanner({ hidden, onOpen, className }: { hidden: boolean; onOpen: () => void; className?: string }) {
  const catalog = useCatalog();
  const client = useQueryClient();
  const cancel = useMutation({
    mutationFn: (modelId: string) => request('catalog.cancel_download', { id: modelId }),
    onSuccess: async () => { await client.invalidateQueries({ queryKey: ['engine', 'catalog.list'] }); },
  });
  if (hidden) return null;
  const active = items(catalog.data).find((row) => row.role !== 'runtime' && downloading(row));
  if (!active) return null;
  const download = object(active.download);
  const done = number(download.done);
  const total = number(download.total);
  const pct = total > 0 ? Math.round(done / total * 100) : 0;
  const activeName = modelDisplayName(active);
  const statusText = download.state === 'extracting' ? `Installing ${activeName}…` : `Downloading ${activeName} ${pct}% (${mib(done)} of ${mib(total)} MiB)`;
  return <div role="status" className={className ?? styles.aiRow} data-testid="model-download-banner">
    <span>{statusText}</span>
    <progress value={done} max={total || 1} />
    <button type="button" onClick={onOpen}>Show setup</button>
    <button type="button" disabled={!nativeAvailable() || cancel.isPending} onClick={() => cancel.mutate(id(active))}>{cancel.isPending ? 'Cancelling…' : 'Cancel'}</button>
  </div>;
}

export function ModelSettings() {
  const catalog = useCatalog();
  const status = useResource('setup.status');
  const used = aiRows.map(([role]) => text(object(status.data?.[role]).model_id)).filter(Boolean);
  return <Panel title="Models & runtime" actions={<ModelArchiveImport templates={items(catalog.data)} />}><AsyncView query={catalog}>{(data) => {
    // Runtimes are fetched with their model.
    const allItems = items(data);
    const visible = allItems.filter((row) => row.role !== 'runtime');
    const installed = visible.filter((row) => row.installed === true);
    const others = visible.filter((row) => row.installed !== true);
    const cards = (rows: RecordData[]) => <Grid>{rows.map((row) => <ModelCard key={id(row)} entry={row} catalogItems={allItems} inUse={used.includes(id(row))} />)}</Grid>;
    return visible.length === 0 ? <Empty title="No models yet" /> : <>{installed.length > 0 && cards(installed)}{others.length > 0 && <FilterDisclosure title="Other models">{cards(others)}</FilterDisclosure>}</>;
  }}</AsyncView></Panel>;
}

function ModelCard({ entry, catalogItems, inUse }: { entry: RecordData; catalogItems: RecordData[]; inUse: boolean }) {
  const license = object(entry.license);
  const name = modelDisplayName(entry);
  const bytes = entry.installed === true ? modelBytes(entry) : downloadPlan(entry, catalogItems).totalSize;
  return <Panel title={name} actions={<><Badge>{aiRows.find(([role]) => role === entry.role)?.[1] ?? humanize(entry.role)}</Badge>{entry.installed === true && <Badge>Installed</Badge>}</>}><dl><dt>{entry.installed === true ? 'Size' : 'Download'}</dt><dd>{formatSize(bytes)}</dd><dt>License</dt><dd>{text(license.spdx ?? entry.license_spdx, 'Review license details')}</dd></dl>{entry.installed === true ? (inUse ? <Badge tone="success">In use</Badge> : <ConfirmCommand trigger="Delete" title={`Delete ${name}?`} message="Removes this model from this computer." operation="catalog.delete" payload={{ id: id(entry), confirmed: true, revision: text(entry.revision) }} />) : <ModelDownload entry={entry} catalogItems={catalogItems} />}</Panel>;
}

/** License review and download; the engine also switches the model's task to it. */
function ModelDownload({ entry, catalogItems, onReview }: { entry: RecordData; catalogItems: RecordData[]; onReview?: () => void }) {
  const client = useQueryClient();
  const download = object(entry.download);
  const done = number(download.done);
  const total = number(download.total);
  const active = downloading(entry);
  const [stalled, setStalled] = useState(false);
  const cancel = useMutation({
    mutationFn: () => request('catalog.cancel_download', { id: id(entry) }),
    onSuccess: async () => {
      setStalled(false);
      await client.invalidateQueries({ queryKey: ['engine', 'catalog.list'] });
    },
  });
  const retry = useMutation({
    mutationFn: async () => {
      if (active) await request('catalog.cancel_download', { id: id(entry) });
      return request('catalog.download', { id: id(entry), accepted_license: true, accepted_destination: true });
    },
    onSuccess: async () => {
      setStalled(false);
      await client.invalidateQueries({ queryKey: ['engine', 'catalog.list'] });
    },
  });
  // "Installing…" only while progress advances: a stuck download or extraction becomes an error with Retry.
  useEffect(() => {
    setStalled(false);
    if (!active) return undefined;
    const timer = window.setTimeout(() => setStalled(true), download.state === 'extracting' ? 300_000 : 60_000);
    return () => window.clearTimeout(timer);
  }, [active, download.state, done]);
  if (active && !stalled) {
    const pct = total > 0 ? Math.round(done / total * 100) : 0;
    return <span>
      <progress value={done} max={total || 1} />{' '}
      <small>{download.state === 'extracting' ? 'Installing…' : `${pct}%, ${mib(done)} of ${mib(total)} MiB`}</small>{' '}
      <button type="button" disabled={!nativeAvailable() || cancel.isPending} onClick={() => cancel.mutate()}>{cancel.isPending ? 'Cancelling…' : 'Cancel'}</button>
      {Boolean(cancel.error) && <ErrorNotice error={cancel.error} />}
    </span>;
  }
  const failed = stalled || download.state === 'failed';
  if (failed) {
    return <>
      <Notice danger>{stalled ? 'The download stopped making progress.' : text(download.error, 'Download failed')}</Notice>
      <Toolbar>
        <button type="button" disabled={!nativeAvailable() || retry.isPending || cancel.isPending} onClick={() => retry.mutate()}>{retry.isPending ? 'Retrying…' : 'Retry'}</button>
        {active && <button type="button" disabled={!nativeAvailable() || cancel.isPending || retry.isPending} onClick={() => cancel.mutate()}>{cancel.isPending ? 'Cancelling…' : 'Cancel'}</button>}
      </Toolbar>
      {(Boolean(retry.error) || Boolean(cancel.error)) && <ErrorNotice error={retry.error ?? cancel.error} />}
    </>;
  }
  return onReview ? <button type="button" onClick={onReview}>Review download…</button> : <ModelDownloadDialog entry={entry} catalogItems={catalogItems} />;
}

/** Size, hardware and licenses, then Download. `onCancel` adds a Back button when shown in place. */
function DownloadReview({ entry, catalogItems, onDone, onCancel }: { entry: RecordData; catalogItems: RecordData[]; onDone: () => void; onCancel?: () => void }) {
  const license = object(entry.license);
  const { runtime, modelSize, runtimeSize, totalSize, diskBytes } = downloadPlan(entry, catalogItems);
  const hardware = entry.gpu === true
    ? (gpuHardwareVerified(runtime) ? 'NVIDIA GPU detected' : 'Requires a compatible NVIDIA GPU')
    : 'CPU';
  const licenseSpdx = text(license.spdx ?? entry.license_spdx);
  const runtimeLicense = runtime && runtimeSize > 0 ? object(runtime.license) : null;
  const runtimeLicenseSpdx = runtimeLicense ? text(runtimeLicense.spdx) : '';
  return <div className={styles.settingsForm}>
    <dl>
      <dt>Processing</dt><dd>On this computer ({hardware})</dd>
      <dt>Total download</dt><dd>{formatSize(totalSize)}</dd>
      {runtimeSize > 0 && <><dt>Includes</dt><dd>{modelSize ? `Model (${formatSize(modelSize)}) and runtime (${formatSize(runtimeSize)})` : 'Runtime only. The model is already installed.'}</dd></>}
      {diskBytes > 0 && <><dt>Free space needed</dt><dd>{formatSize(diskBytes)} while installing (the download is checked and unpacked first)</dd></>}
      {licenseSpdx && <><dt>Model license</dt><dd>{licenseSpdx}</dd></>}
    </dl>
    <Details value={entry} title="Technical details" />
    {text(license.text ?? entry.license_text) && <details><summary>Model license terms</summary><p className={styles.preWrap}>{text(license.text ?? entry.license_text)}</p></details>}
    {runtimeLicense && <details><summary>Runtime license terms</summary><p>{runtimeLicenseSpdx}</p><p className={styles.preWrap}>{text(runtimeLicense.text)}</p></details>}
    <CommandForm operation="catalog.download" fixed={{ id: id(entry), accepted_license: true, accepted_destination: true }} fields={[]} submit="Download" confirm="I accept the license terms." onSuccess={onDone} extraActions={onCancel && <button type="button" onClick={onCancel}>Back</button>} />
  </div>;
}

function ModelDownloadDialog({ entry, catalogItems }: { entry: RecordData; catalogItems: RecordData[] }) {
  const [open, setOpen] = useState(false);
  return <Modal open={open} onOpenChange={setOpen} trigger={<button type="button">Review download…</button>} title={modelDisplayName(entry)}>
    <DownloadReview entry={entry} catalogItems={catalogItems} onDone={() => setOpen(false)} />
  </Modal>;
}

/** One model in a dialog (Get started, Change): the download review opens in place, not in a second dialog. */
function ModelRow({ entry, catalogItems, current, recommended = false }: { entry: RecordData; catalogItems: RecordData[]; current: string; recommended?: boolean }) {
  const [reviewing, setReviewing] = useState(false);
  const installed = entry.installed === true;
  const name = modelDisplayName(entry);
  const note = modelNote(entry);
  const { modelSize, runtimeSize, totalSize } = downloadPlan(entry, catalogItems);
  const detail = runtimeSize ? (modelSize ? ' including runtime' : ' for the runtime') : '';
  const review = reviewing && !installed && !downloading(entry);
  // One block, so lists that lay rows out side by side keep the review under its row.
  return <div>
    <article className={styles.aiRow}>
      <div>
        <strong>{name}</strong>
        {recommended && <span>Recommended</span>}
        {note && <span>{note}</span>}
        <span>{installed ? 'Installed' : `${formatSize(totalSize)} download${detail}`}</span>
      </div>
      {installed && id(entry) === current ? <Badge tone="success">In use</Badge> : installed ? <CommandButton operation="catalog.download" payload={{ id: id(entry), accepted_license: true, accepted_destination: true }}>Use</CommandButton> : review ? null : <ModelDownload entry={entry} catalogItems={catalogItems} onReview={() => setReviewing(true)} />}
    </article>
    {review && <DownloadReview entry={entry} catalogItems={catalogItems} onDone={() => setReviewing(false)} onCancel={() => setReviewing(false)} />}
  </div>;
}

function ModelList({ role, current }: { role: string; current: string }) {
  const catalog = useCatalog();
  return <AsyncView query={catalog} isEmpty={!items(catalog.data).some((row) => row.role === role)} empty={<Empty title="No models for this component" />}>{(data) => {
    const allItems = items(data);
    return allItems.filter((row) => row.role === role).sort((a, b) => Number(b.installed === true) - Number(a.installed === true)).map((row) => <ModelRow key={id(row)} entry={row} catalogItems={allItems} current={current} />);
  }}</AsyncView>;
}

const aiRows = [['asr', 'Transcription', 'transcription model'], ['diarization', 'Speaker labels', 'speaker labels model'], ['llm', 'Summaries, actions & minutes', 'summaries model']] as const;

/** Speaker model worker state from setup.status (`stopped | loading | ready`). */
export const speakerStateLabel = (state: string): string => state === 'ready' ? 'Ready' : state === 'loading' ? 'Loading…' : 'Not running';

/** What transcription, speaker labels and summaries currently use, each with a Change button. The one place the speaker model state shows. */
export function AiSettings() {
  const status = useResource('setup.status', {}, true, (data) => text(object(data?.diarization).state) === 'loading');
  return <Panel><AsyncView query={status}>{(data) => aiRows.map(([role, title, noun]) => {
    const choice = data[role] ? object(data[role]) : null;
    const speakerState = role === 'diarization' ? text(choice?.state) : '';
    return <article key={role} className={styles.aiRow}><div><span className={styles.aiTitle}>{title}</span><strong>{choice ? <>{choiceLabel(choice)}{(choice.gpu === true || (role === 'llm' && text(choice.adapter) !== text(choice.label))) && <> <Badge>{choice.gpu === true ? 'GPU' : PROVIDERS[text(choice.adapter)] ?? text(choice.adapter)}</Badge></>}{speakerState && <> <Badge tone={speakerState === 'ready' ? 'success' : 'neutral'}>{speakerStateLabel(speakerState)}</Badge></>}</> : 'Not set up'}</strong></div><Modal trigger={<button aria-label={`${choice ? 'Change' : 'Set up'} ${noun}`}>{choice ? 'Change' : 'Set up'}</button>} title={title}>{role === 'llm' ? <LlmSetup /> : <ModelList role={role} current={text(choice?.model_id, '')} />}</Modal></article>;
  })}</AsyncView></Panel>;
}

const GET_STARTED = 'get-started';

/** Open state for the Get started dialog (shared, so any "Set up transcription" opens it); opens itself once on first launch while transcription is unset. */
export function useGetStarted() {
  const client = useQueryClient();
  const setup = useResource('setup.status');
  const preferences = useNativeResource('native_preferences_get');
  const open = useInterface((state) => state.getStartedOpen);
  const setOpen = useInterface((state) => state.setGetStartedOpen);
  const shown = text(object(object(preferences.data?.preferences ?? preferences.data).selected_tabs)[GET_STARTED]);
  useEffect(() => {
    if (setup.data?.asr_ready !== false || !preferences.isSuccess || shown || !nativeAvailable()) return;
    setOpen(true);
    void updatePreferences({ selected_tabs: { [GET_STARTED]: 'shown' } }).then(() => client.invalidateQueries({ queryKey: ['native'] }));
  }, [setup.data?.asr_ready, preferences.isSuccess]);
  return [open, setOpen] as const;
}

/** Audio is not kept unless chosen; say so before the first meeting, since only kept audio can be transcribed again. */
function KeepAudioSetup() {
  const settings = useResource('settings.get');
  const client = useQueryClient();
  const stored = item(settings.data);
  const saved = object(stored.nonsecret_settings ?? stored.settings);
  const recording = object(saved.recording);
  const days = saved.retention_days === null ? null : number(saved.retention_days ?? 7);
  const save = useMutation({
    mutationFn: (enabled: boolean) => request('settings.save', { expected_revision: revision(stored) ?? 1, settings: { recording: { ...recording, enabled } } }),
    onSuccess: async () => { await client.invalidateQueries({ queryKey: ['engine'] }); },
  });
  return <div className={styles.settingsForm}>
    <label className={styles.check}><input type="checkbox" checked={recording.enabled === true} disabled={!nativeAvailable() || !settings.isSuccess || save.isPending} onChange={(event) => save.mutate(event.target.checked)} />{days === null ? 'Keep meeting audio' : `Keep meeting audio for ${days} day${days === 1 ? '' : 's'}`}</label>
    <small>Off by default. Kept audio can be played back and transcribed again with another model. Get everyone's consent first.</small>
    {Boolean(save.error) && <ErrorNotice error={save.error} />}
  </div>;
}

function SummarySetup() {
  const status = useResource('setup.status');
  const descriptors = items(useResource('providers.descriptors').data);
  const consents = items(useResource('consents.list').data);
  const connections = items(useResource('entity.list', { collection: 'provider_connections' }).data);
  const client = useQueryClient();
  const ollama = object(status.data?.ollama);
  const models = (Array.isArray(ollama.models) ? ollama.models : []).map((name) => text(name)).filter(Boolean);
  const [model, setModel] = useState('');
  const [showForm, setShowForm] = useState(false);
  const [otherProvider, setOtherProvider] = useState(false);
  const [agreed, setAgreed] = useState(false);
  const picked = model || models[0] || '';
  const destination = consentHost('ollama', '', picked);
  const ollamaConnection = connections.find((row) => text(row.adapter_id) === 'ollama');
  const consented = Boolean(ollamaConnection) && consents.some((row) => text(row.destination_fingerprint) === destinationOf(ollamaConnection!) && !row.revoked_at);
  const use = useMutation({
    mutationFn: () => request('setup.llm', { adapter: 'ollama', model: picked, ...(destination ? { accepted_destination: agreed || consented } : {}) }),
    onSuccess: async () => { await client.invalidateQueries({ queryKey: ['engine'] }); },
  });
  const consentError = use.error instanceof ApplicationError && use.error.code === 'consent_required';
  const askConsent = Boolean(destination) && (!consented || consentError);
  const hasProviders = descriptors.some((descriptor) => Array.isArray(descriptor.roles) && descriptor.roles.includes('llm'));
  const hasOllamaModels = ollama.available === true && models.length > 0;
  const activeLlm = status.data?.llm ? object(status.data.llm) : null;

  if (status.data?.llm_ready === true && activeLlm && !showForm && !otherProvider) {
    return <article className={styles.aiRow}>
      <div>
        <strong>{text(activeLlm.label, 'Configured')}</strong>
        <span>Ready for summaries and actions</span>
      </div>
      {hasProviders && <button type="button" onClick={() => setShowForm(true)}>Change</button>}
    </article>;
  }

  if (hasOllamaModels && !otherProvider) {
    return <div className={styles.settingsForm}>
      <small>Not required for local transcription. Ollama is running on this computer.</small>
      {models.length > 1 && <FieldInput field={{ name: 'model', label: 'Model', type: 'select', options: models.map((name) => ({ value: name, label: name })) }} value={picked} onChange={(value) => { setModel(text(value)); setAgreed(false); use.reset(); }} />}
      {askConsent && <label className={styles.check}><input type="checkbox" checked={agreed} onChange={(event) => setAgreed(event.target.checked)} />Send meeting data to {destination}</label>}
      <Toolbar>
        <button type="button" disabled={!nativeAvailable() || (askConsent && !agreed) || use.isPending} onClick={() => use.mutate()}>{use.isPending ? 'Saving…' : `Use ${picked}`}</button>
        {hasProviders && <button type="button" onClick={() => setOtherProvider(true)}>Use another provider</button>}
      </Toolbar>
      {Boolean(use.error) && <ErrorNotice error={use.error} />}
      {use.isSuccess && <Notice>Summaries are set up.</Notice>}
    </div>;
  }

  if (!showForm && !otherProvider) {
    return <div className={styles.settingsForm}>
      <small>Transcription works without this. You can add summaries later in Settings.</small>
      {hasProviders && <Toolbar><button type="button" onClick={() => setShowForm(true)}>Set up summaries</button></Toolbar>}
    </div>;
  }

  if (!hasProviders) {
    return <small>No summary providers are available yet.</small>;
  }

  return <LlmSetup />;
}

/** Whisper with a suitable GPU, TinyASR on modest computers, Parakeet otherwise. */
export function recommendedAsr(asr: RecordData[], device: { hardwareConcurrency: number; deviceMemory?: number } = navigator) {
  const find = (model: string) => asr.find((row) => id(row) === model);
  // deviceMemory is approximate GiB, rounded to a power of two.
  const modest = device.hardwareConcurrency <= 4 || (device.deviceMemory ?? 8) <= 4;
  return asr.find((row) => id(row) === 'whisper-large-v3-turbo' && row.gpu === true)
    ?? (modest ? find('tinyasr-en-es-it-pt') : undefined)
    ?? find('parakeet-tdt-v3-int8')
    ?? asr[0];
}

/** First-run setup: what the app does, transcription, audio, optional summaries, then the first meeting. */
export function GetStarted({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const status = useResource('setup.status');
  const catalog = useCatalog();
  const setNewMeetingOpen = useInterface((state) => state.setNewMeetingOpen);
  const allItems = items(catalog.data);
  const asr = allItems.filter((row) => row.role === 'asr' && !row.blocked_reason);
  const recommended = recommendedAsr(asr);
  const current = text(object(status.data?.asr).model_id, '');
  const speakers = allItems.filter((row) => row.role === 'diarization' && !row.blocked_reason);
  const currentSpeakers = text(object(status.data?.diarization).model_id, '');
  const anyDownloading = allItems.some(downloading);
  const ready = status.data?.asr_ready === true;
  const closeLabel = anyDownloading ? 'Continue in background' : ready ? 'Close' : 'Skip for now';
  return <Modal open={open} onOpenChange={onOpenChange} title="Get started">
    <p>Meeting Assistant records your meetings and transcribes them on this computer. Choose a transcription model to begin; summaries are optional.</p>
    <h3>Local transcription</h3>
    <AsyncView query={catalog} isEmpty={asr.length === 0} empty={<Empty title="No local transcription models available" />}>{() => <>
      {recommended && <ModelRow entry={recommended} catalogItems={allItems} current={current} recommended />}
      {asr.length > 1 && <FilterDisclosure title="Other models">{asr.filter((row) => row !== recommended).map((row) => <ModelRow key={id(row)} entry={row} catalogItems={allItems} current={current} />)}</FilterDisclosure>}
    </>}</AsyncView>
    <h3>Audio</h3>
    <KeepAudioSetup />
    {speakers.length > 0 && <>
      <h3>Speaker labels (optional)</h3>
      {speakers.map((row) => <ModelRow key={id(row)} entry={row} catalogItems={allItems} current={currentSpeakers} />)}
    </>}
    <h3>Summaries (optional)</h3>
    <SummarySetup />
    <Toolbar>
      {ready && <button type="button" className={buttonClass.primary} onClick={() => { onOpenChange(false); setNewMeetingOpen(true); }}>Start your first meeting</button>}
      <button type="button" onClick={() => onOpenChange(false)}>{closeLabel}</button>
    </Toolbar>
  </Modal>;
}

function ModelArchiveImport({ templates }: { templates: RecordData[] }) {
  const [templateId, setTemplateId] = useState('');
  const [unreviewed, setUnreviewed] = useState(false);
  const [licensed, setLicensed] = useState(false);
  const client = useQueryClient();
  const operation = useMutation({ mutationFn: async () => {
    const grant = await nativeRequest('file_grant', { purpose: 'import_model' });
    if (grant.cancelled) return { cancelled: true };
    return request('catalog.import_model', { template_id: templateId, grant_id: grant.grant_id ?? '', accepted_unreviewed: unreviewed, accepted_license: licensed });
  }, onSuccess: async () => { await client.invalidateQueries({ queryKey: ['engine'] }); } });
  const selected = templates.find((entry) => id(entry) === templateId);
  return <Modal trigger={<button>Import model archive…</button>} title="Import model archive">
    <FieldInput field={{ name: 'template_id', label: 'Model layout', type: 'select', options: [{ value: '', label: 'Choose layout' }, ...templates.filter((entry) => entry.kind !== 'runtime' && entry.executable !== true).map((entry) => ({ value: id(entry), label: label(entry) }))] }} value={templateId} onChange={(value) => setTemplateId(text(value))} />
    {selected && <Details title="Details" value={selected} />}
    <label className={styles.check}><input type="checkbox" checked={unreviewed} onChange={(event) => setUnreviewed(event.target.checked)} />I understand this archive is unreviewed.</label>
    <label className={styles.check}><input type="checkbox" checked={licensed} onChange={(event) => setLicensed(event.target.checked)} />I have the right to use this model under its license.</label>
    <button disabled={!nativeAvailable() || !templateId || !unreviewed || !licensed || operation.isPending} onClick={() => operation.mutate()}>{operation.isPending ? 'Importing…' : 'Choose archive and import'}</button>
    {Boolean(operation.error) && <ErrorNotice error={operation.error} />}
    {Boolean(operation.isSuccess) && <><Notice>Imported. Choose it with Change at the top of this tab.</Notice><Details title="Details" value={operation.data} /></>}
  </Modal>;
}

